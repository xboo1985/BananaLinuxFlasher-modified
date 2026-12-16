# 重刷后开机黑屏：根因分析与刷机工具改进方案

> 诊断日期：2026-12-16
> 目标卡：Disk 3（Generic Mass-Storage，29.12 GB，USB，GPT，盘符 G:）
> 镜像：`banana-rgds-plus.img.gz`（官方 0.7.0 RG DS Plus，已核对为正品）
> 结论先行：**卡上数据基本完好，但 GPT 主表头（LBA1）残留了旧值，分区表指针指向错误扇区，导致掌机 bootloader 找不到 boot / root 分区而黑屏。**

**落地状态（2026-12-16 更新）**：P0-1 / P0-2 / P1-1 / P1-2 已在 v2.3.0 实现；
**P-1「分区外 U-Boot 引导链」已在 v2.4.0 实现并提升为最高优先级**；P2 项未做。
各项落地情况见第 4 节各小节的「✅ 已实现」标记。

---

## 0. 前置：分区外引导链，优先级高于本文所有分区内检查

RK3568 的启动链是三段式，前两段**完全在分区之外**，且执行顺序在读写 GPT 之前：

| 阶段 | 位置 | 内容 | 签名（实测镜像） |
| --- | --- | --- | --- |
| BootROM | LBA 64（32 KiB） | idbloader：DDR 初始化 + SPL | `524b4e53` = **RKNS** |
| SPL | LBA 16384（8 MiB） | u-boot.itb（FIT 镜像） | `d00dfeed` = **FIT** |
| U-Boot | 读 GPT | 找到 `boot` / `banana-root-a` | — |

含义很直接：**GPT 坏了 U-Boot 还能起，U-Boot 坏了连 U-Boot 都起不来。**
因此任何「只看分区」的校验都有盲区——包括本文第 1–3 节最初的分析。对镜像
`banana-rgds-plus.img.gz` 的只读扫描已确认两段签名都在位：

```
non-zero sector runs: LBA 0..2 | 64..64 | 67..470 | 472..4095 | ...
LBA  64 (offset  32768): 524b4e53...  |RKNS............................|
LBA 16384 (offset 8388608): d00dfeed...  |................................|
LBA 32768 (offset 16777216): eb3c906d...  |.<.mkfs.fat...BANANA-BOOTFAT16|
```

所以 v2.4.0 的校验与修复顺序都改为：**先引导链，后分区表**。

---

## 1. 诊断证据

### 1.1 镜像与卡的分区布局（一致）

| 分区 | 镜像 LBA | 起始偏移 | 大小 |
| --- | --- | --- | --- |
| `boot` | 32768–163839 | 16 MiB | 64 MiB |
| `banana-root-a` | 163840–688127 | 80 MiB | 256 MiB |
| `banana-root-b` | 688128–1212415 | 336 MiB | 256 MiB |

### 1.2 GPT 关键扇区逐扇区比对（镜像 vs 卡）

| 扇区 | 内容 | 是否一致 |
| --- | --- | --- |
| LBA0 | 保护 MBR | ✅ 一致 |
| **LBA1** | **GPT 主表头** | ❌ **不一致（唯一损坏扇区）** |
| LBA2 | 主条目表（128 条） | ✅ 一致 |
| LBA3 | 条目表续 | ✅ 一致 |
| LBA1212455 | 备份表头 | ✅ 一致 |
| LBA1212423 | 备份条目表 | ✅ 一致 |

### 1.3 表头字段对比

| 字段 | 镜像 | 卡上 |
| --- | --- | --- |
| 分区表位置 `entries_lba` | 2 | **18733（错误）** |
| 条目数 | 128 | 128 |
| 条目大小 | 128 | 128 |
| 条目表 CRC32 | `0x5BB78720` | `0x5BB78720`（一致） |
| 备份表 / 可用区间 | 1212455 / 1212422 | 被按整卡 29.12 GB 改写为 61067263 / 61067230 |

- 卡上 LBA18733 处是**旧固件遗留的乱码分区表**（条目名、起止 LBA 全是非法值）。
- 条目表 CRC 与镜像一致，说明**真正的分区表内容（LBA2）没有损坏**，只是表头把"去哪里找这张表"指错了位置。

### 1.4 数据完整性（排除半截写入 / rootfs 损坏）

- `banana-root-a`：squashfs 魔数 `hsqs` 正常；1 MiB / 64 MiB / 200 MiB 三个抽样窗口与镜像**逐字节一致**。
- `banana-root-b`：镜像与卡均为空槽（全零），抽样一致，符合 A/B 布局。
- boot 分区可见：
  - `a/Image`（内核，10,472,213 B）
  - `a/rk3568-anbernic-rg-ds-plus.dtb`（设备树，74,762 B）
  - `extlinux/extlinux.conf`（591 B）
  - `a/boot-confirm`（2 B）
- `extlinux.conf`：`DEFAULT a`，`LINUX /a/Image`，`FDT /a/...dtb`，`root=PARTLABEL=banana-root-a rootfstype=squashfs ro`，配置本身正确。
- 镜像 SHA-256：`5d5e25ea93518ce67e093c9d29995bc79990b6b0905c27cd2a5209c9a1b93475`（官方 0.7.0 plus 件，正品）。

> 注：boot 分区整区哈希与镜像不同，差异主要来自 Windows 挂载后写入的 `System Volume Information` 与 FAT 元数据/时间戳；内核与配置文件在位，未见内容损坏迹象。

## 2. 根因链

1. 写盘后，卡上 **GPT 主表头（LBA1）没有变成镜像的表头**，残留了写盘前旧固件的表头：它把主条目表位置指向旧扇区 **18733**，备份表/可用区间也按整卡容量被改写。
2. 掌机 bootloader / 内核按表头给出的 `entries_lba=18733` 去读分区表，读到的是**乱码旧表**，无法识别 `boot` 与 `banana-root-a` 分区。
3. 分区解析失败 → 加载不到内核（或内核起来后挂载不到 rootfs）→ **黑屏**。
4. 与镜像无关：镜像正品、root-a 数据完整、主/备分区表内容完好；**不是半截写入，也不是 rootfs 损坏**。

> 机制待复现：顺序整盘写入理论上会覆盖 LBA1。LBA1 为何残留旧值，可能是写入收尾阶段磁盘被系统重新挂载后表头被回写，或本次刷机使用的是更早版本、回读校验不完整。需要在改进版工具上按下方方案复现观察。

## 3. 现有校验为什么没拦住

当前 `verify_written_image` 从偏移 0 整盘逐字节比对，且在卷未挂载的保护窗口内执行，但存在以下缺口：

- **没有对 GPT 表头字段 / 条目 CRC 做独立断言**：只靠整盘字节比对，未把"MBR / 表头 / 主表 / 备份表"作为必检结构单独核验。
- **收尾未复核**：退出保护窗口、系统重新挂载之前，没有再读一次 LBA1 表头与 LBA2 条目表；若表头在收尾时被系统改写，校验抓不到。
- **写前未清头**：Windows 擦除走 `diskpart clean`（只删分区表，不清零表头/条目表/备份表），旧表头存在残留空间。
- **缺少补救路径**：没有"只修复 GPT 引导结构、不重刷系统"的功能；数据完好但表头损坏时，只能整盘重刷。

## 4. 改进方案（按优先级）

### P-1　分区外 U-Boot 引导链：预检 + 写后校验 + 优先修复　✅ 已实现（v2.4.0）

引导链区间固定为 `LBA 64 .. 32767`（32 KiB – 16 MiB），即 idbloader 起点到 `boot`
分区起点；在区间内 `LBA < 16384` 归 idbloader、`>= 16384` 归 u-boot.itb。

- `check_boot_chain_magic(image)`：镜像 LBA 64 必须 `RKNS`、LBA 16384 必须
  `d00dfeed`，否则预检就拦下，**不碰卡**：
  「镜像缺少 U-Boot 引导程序：LBA 64（32 KiB）处没有 idbloader 签名…写进去掌机会黑屏。」
- `verify_boot_chain(image, device, cancel, log)`：先查卡上两个签名，再整段逐字节比对。
  报错直指具体段与结论：
  「引导程序损坏：卡上 LBA 64 的 idbloader 签名是 00000000，不是 RKNS。BootROM 读不到
  DDR 初始化代码，掌机会开机黑屏、无任何输出。」
  「引导程序不一致：8.0 MiB 起（LBA 16384，u-boot.itb 区域）卡上与镜像不同。分区表再好
  也救不了：这一段是 BootROM / SPL 直接加载的。」
- `repair_boot_chain_from_image(...)`：**先写引导链**；分区表按 2.5.1 的判据只在确实
  不可引导时才重写，健康卡（含系统自建的 `banana-data`）原样保留。
- `zero_gpt_regions` 刻意**不清**引导链：若清零后写入中断，卡会连 BootROM 阶段都过不去，
  比 GPT 坏更糟。

### P0-1　写后 GPT 结构强校验（堵住同类黑屏）　✅ 已实现

新增 `verify_gpt_layout(image, device, cancel, log)`，在整盘回读之外**独立解析并比对 GPT 结构**。
判据在 v2.4.1 改为「结构性可引导」——系统首启会**合法地**扩展分区表并新建
`banana-data`，逐字节比对会把健康卡判坏、修复时抹掉数据分区：

- 保护 MBR（LBA0）：有 `0x55AA` 签名 + 存在 `0xEE` 保护记录，长度可变；
- 主表头 `entries_lba`：必须等于镜像（黑屏的唯一直接原因）；
- 卡自身 GPT 自洽：主/备表头与各自条目表 CRC 相符，`entries_lba ≥ 2`；
- 镜像定义的每个分区都在卡上存在，起止 LBA 一致；
- 卡上多出的分区只报告（`extra_parts`），不删除。

校验在卷卸载、原始句柄下进行。失败时明确报出具体结构名，例如：

- `GPT 主表头损坏：分区表位置指向 LBA 18733，该位置无法读取（…）。分区表指针已失效。`
- `GPT 校验失败：主表头字段 entries_lba 不一致（卡上 18733，镜像 2）。分区表指针已损坏，掌机将无法找到启动分区。`
- `GPT 校验失败：主条目表（分区表）与镜像不一致。`
- `GPT 校验失败：卡上缺少备份 GPT 表头（已被清空）。`

两条写盘路径（提权助手 `_privileged_write_main`、非提权 `FlashWorker.run`）都已接入。

### P0-2　写前清头，消除旧表头残留　✅ 已实现

- **Windows**：`diskpart clean` 之后、流式写镜像之前，`zero_gpt_regions` 先把保护 MBR、
  主表头、主条目表（`0 .. 2*512 + count*entry_size`）与备份表（`alt_lba` 起
  `512 + count*entry_size`）写零并 `fsync`，再写镜像；零区范围从镜像 GPT 反推，
  不会越界到数据区。
- **POSIX**：同一条代码路径（按 `device["raw"]` 打开），同样只清零头部与末尾备份区，
  不全盘清零，不牺牲速度。

### P1-1　收尾复核，防止系统挂载回写表头　✅ 已实现

`post_write_recheck(image, device, cancel, log)` 在保护窗口**退出之后**执行：

1. 等 2 秒（`POST_WRITE_SETTLE_SECONDS`），给 Windows 重新挂载卡和可能的回写留出时间窗；
2. 再跑一次 `verify_gpt_layout`；
3. 若发现结构已被改写，**自动调用修复逻辑从镜像重建分区表并复验**，把「静默坏卡」
   变成「自动愈合」，不需要用户再刷一次。

### P1-2　"修复引导链（不重刷系统）"功能　✅ 已实现

`repair_boot_chain_from_image(image, device, log)`：

- **先**回写分区外引导链（idbloader + u-boot.itb，32 KiB–16 MiB 整段）；
- **再**从镜像提取保护 MBR、主表头、主条目表、备份表头、备份条目表，回写对应扇区；
- **不触碰** boot / root-a / root-b 数据区（`tests/gpt_test.py` 有逐字节断言）；
- 回写后先跑 `verify_boot_chain` 再跑 `verify_gpt_layout`，最后做 P1-1 收尾复核。

GUI 第 3 步按钮为 **`修复引导链（U-Boot）`**（`repair_gpt()`）：要求先选好本地镜像
（作为参照），确认框明确列出「① 分区外 U-Boot 引导程序 ② 分区表」两项、并说明系统数据
不会被改动；Windows 下走同一条 UAC 提权助手通道（`action="repair"`），日志与进度复用
现有管线。

### P2-1　预检与界面明细　未做

- 预检阶段解析镜像 GPT：签名合法、表头/条目 CRC 自洽、含 `boot` 与 `banana-root-a`，并记录分区表位置。
- 校验结果界面逐项显示：MBR / 表头 / 主表 / 备份表 / boot / root-a / root-b 的 √ 或 ×。

### P2-2　可观测性　未做

- 写盘日志记录关键结构扇区的回读哈希（前 16 KiB、备份表）。
- 失败报告附 GPT 表头字段对比（`entries_lba`、条目 CRC），便于定位。

## 5. 验证计划

- **单测**　✅ 已完成：`tests/gpt_test.py` 用合成镜像 + 内存假设备，覆盖
  一致放行、**idbloader 被清空被拒（且先于 GPT 报出）**、**u-boot.itb 坏一字节被拒**、
  `entries_lba=18733` 被拒、主条目表改一字节被拒、备份表头缺失被拒、
  `zero_gpt_regions` 只清 GPT 且引导链与数据区完好、`repair_boot_chain_from_image`
  把引导链与表头一起修好且数据区未变、`check_boot_chain_magic` 拦住无引导程序镜像、
  `post_write_recheck` 对干净卡直接放行。
- **回归**　✅ 已完成：`smoke_test.py` / `validation_test.py` / `e2e_local_image_test.py` /
  `gui_smoke_test.py` 在 v2.4.0 上全部通过。
- **真机**　待执行：插回卡后，用 `compare_uboot.py` 先比对分区外引导链，再用
  「修复引导链（U-Boot）」回写，然后插机测试。

## 6. 当前这张卡的临时处理建议

- **首选**：插回卡，用 v2.4.0 的 `修复引导链（U-Boot）` 回写——按启动顺序先修分区外
  引导链、再修分区表，不必整盘重刷，且不动系统数据。
- **次选**：整盘重刷一次，确认字节回读 + 引导链校验 + GPT 结构校验 + 收尾复核全部通过
  后再拔卡。
- 修复前，反复插拔试机无法解决问题。若引导链与分区表都修好仍黑屏，再按 0.7.0 实机
  兼容方向排查（切换 `BANANA-BOOT/extlinux/extlinux.conf` 的 `DEFAULT a` / `DEFAULT b`
  槽位、换可靠 TF 卡、回退 0.5.0 干净卡镜像）。

## 7. 只读诊断工具

- `scan_uboot.py` — 扫描镜像，定位 idbloader / u-boot.itb 与所有 FIT 魔数、非零扇区区间。
- `compare_uboot.py` — 用 `CreateFileW` + `SetFilePointer` 读裸盘，逐字节比对
  卡与镜像的引导链（需卡在位；盘号在脚本顶部 `DEV` 常量）。
