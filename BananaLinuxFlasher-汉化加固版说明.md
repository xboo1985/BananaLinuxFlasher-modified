# BananaLinux Flasher 汉化加固版 · 说明文档

> 版本：**v2.4.1**（简体中文界面，分区外 U-Boot 引导链优先 + GPT 结构性加固 + 引导链修复）
> 适用系统：Windows（主用）/ Linux / macOS
> 目标机型：Anbernic RG DS、Anbernic RG DS Plus、Retroid Pocket Classic（BananaOS / BananaLinux）
> 工具仓库参考：`https://github.com/jesussaves-dev/banana-linux-flasher`
> 系统仓库：`https://github.com/Bananalinux/BananaLinux`

---

## 1. 这是什么

本工具是在上游 `banana-linux-flasher`（单文件、纯 Python 标准库 Tkinter 程序）基础上改造的刷机工具，用于把 BananaOS 整盘镜像写入 TF 卡。相比上游，本版本在三个方向上做了加固：

1. **支持选择本地镜像**：不必再强制从 GitHub 下载，可直接选用本机已下载好的 `.img` / `.img.gz`。
2. **写前预检 + 写后回读校验**：在写卡前后各加一道完整性检查，避免「写入不完整却显示成功」，插回掌机才黑屏的问题。
3. **引导链加固（v2.3.0 / v2.4.0）**：按 RK3568 的真实启动顺序，先管分区外的 U-Boot（idbloader / u-boot.itb），再管分区表；加了预检、写前清 GPT、写后双段强校验、收尾自动复核自愈，以及「修复引导链、不重刷系统」的补救入口。

v2.2.0 把全部面向用户的界面文案汉化为简体中文。


---

## 2. 功能一览

### 2.1 镜像来源（两条路径）

| 路径 | 说明 |
| --- | --- |
| 在线下载 | 自动解析 GitHub 最新 release，按机型选取对应镜像资源，下载到临时目录后校验、写卡。 |
| 本地镜像 | 点「选择本地镜像 …」直接选本机已下载的 `.img` 或 `.img.gz`；断网也能写卡。 |

- **格式自适应**：`.img.gz` 流式解压写入，`.img` 直接读取；判断依据是 gzip 魔数（`1f 8b`），不是扩展名，改后缀不会误判。
- **机型猜选**：按文件名自动预选机型：
  - `banana-rgds-plus.*` → RG DS Plus
  - `banana-rgds.*` → RG DS
  - `banana-retroid-pocket-classic.*` → Retroid Pocket Classic
  - 识别不出时保持手选。

### 2.2 写前镜像预检（选中本地文件后、写卡之前执行）

预检不通过会直接拦下，**不会触碰 TF 卡**：

- **解压到底并校验 CRC**：gzip 一路解到结尾，中途损坏 / 截断（下载不完整）直接报错。
- **多段 gzip 属于正常**：官方镜像可能由多段拼接的 gzip 成员打包（0.7.0 即如此），预检只确认整条流能干净解压到底，不按「成员数 > 1」误判。
- **结构检查**：解压出的磁盘镜像必须是 GPT，且包含 `boot` 和 `banana-root-a` 分区；把 `.update.tar` OTA 包、文档、下载占位文件误选进来会被拦下。
- **体积下限**：解压后不足约 96 MiB 视为错误文件。
- **校验和对照**：若当前机型能解析到官方 release 的 SHA-256，本地文件哈希不一致会拒绝写卡；解析不到官方校验和时，记录并打印文件 SHA-256 供手动核对。

### 2.3 写后回读校验

写完之后把卡重新读一遍，与镜像逐字节比对：

- 写入中途中断、卡故障、写卡过程中被拔出，都会在这一步以明确报错暴露，而不是插回掌机才表现为黑屏。
- 比对到的第一个不一致偏移会写进错误信息。
- 联网下载路径同样走这道回读校验。

### 2.4 分区外 U-Boot 引导链（v2.4.0，**优先级高于分区表**）

RK3568 启动是三段式，前两段完全在分区之外，且发生在读分区表之前：

| 阶段 | 位置 | 内容 | 签名 |
| --- | --- | --- | --- |
| BootROM | LBA 64（32 KiB） | idbloader：DDR 初始化 + SPL | `RKNS` |
| SPL | LBA 16384（8 MiB） | u-boot.itb（FIT 镜像） | `d00dfeed` |
| U-Boot | 读 GPT | 找到 `boot` / `banana-root-a` | — |

**GPT 坏了 U-Boot 还能起，U-Boot 坏了连 U-Boot 都起不来**，所以校验与修复都以引导链为先：

| 环节 | 函数 | 行为 |
| --- | --- | --- |
| 预检 | `check_boot_chain_magic` | 镜像必须有 `RKNS` / FIT 签名，否则不碰卡直接拦下 |
| 写后校验 | `verify_boot_chain` | 比对 LBA 64–32767 整段，先查签名再逐字节；报错点名 idbloader 或 u-boot.itb |
| 修复 | `repair_boot_chain_from_image` | **先**回写引导链；分区表只有在确实不能引导时才重写 |
| 写前清零 | `zero_gpt_regions` | **刻意只清 GPT**，不清引导链（清了万一写中断就真的无法启动） |

### 2.5 GPT 结构加固（v2.3.0）

实测发现，写过一遍的卡可以整盘字节完全正确，却仍然开机黑屏：LBA1 的 GPT 主表头指向了
旧固件遗留的分区表位置（`entries_lba=18733` 而不是 `2`），掌机 bootloader 按表头找不到
`boot` / `banana-root-a`。为此加了三道防线：

| 防线 | 位置 | 作用 |
| --- | --- | --- |
| 写前清头 | `zero_gpt_regions` | 写镜像前把保护 MBR / 主表头 / 主表 / 备份表精确清零，掐掉旧表残留。 |
| 写后结构强校验 | `verify_gpt_layout` | 独立解析镜像与卡的两套 GPT，按「结构性可引导」判定（见 2.5.1），失败时指名到具体结构。 |
| 收尾复核 + 自愈 | `post_write_recheck` | 裸句柄关闭、系统可能重新挂载之后，等 2 秒再验引导链与分区表；被改写就自动从镜像重建并复验。 |

### 2.5.1 判据为什么是「结构性」而不是「等于镜像」（v2.4.1）

BananaOS 首次开机时会**合法地**改写分区表：把 GPT 从镜像大小扩展到整卡，并在
`banana-root-b` 之后新建 `banana-data` 数据分区。这会让卡上的 `alt_lba`、`last_usable`、
条目 CRC，以及保护 MBR 里 `0xEE` 记录的长度字段都与镜像不同——**但卡是健康的**。

v2.4.0 按「逐字节等于镜像」判定，于是把这种卡判成坏卡；此时点「修复引导链」会把镜像的
3 分区表写回去，**抹掉 `banana-data`**。v2.4.1 的判据：

| 检查项 | 判据 |
| --- | --- |
| 保护 MBR | `0x55AA` 签名 + 存在 `0xEE` 保护记录（长度可变，只提示） |
| 主表头 `entries_lba` | 必须等于镜像（黑屏的唯一直接原因） |
| 卡自身 GPT 自洽 | 主/备表头 CRC 与各自条目表 CRC 相符，`entries_lba ≥ 2` |
| 镜像定义的分区 | 每个都在卡上存在且起止 LBA 一致 |
| 额外分区 | 只报告（`extra_parts`），不删除 |

修复入口先只读判定：分区表已可引导时**只写引导链、跳过 GPT**，日志会写明
「分区表已可引导，含系统创建的分区 banana-data → 原样保留，不重写」。

### 2.6 设备安全保护

- 只列出物理磁盘；操作系统所在盘 / 装有已挂载卷的盘会被标记为受保护，禁止写入。
- 写前复核所选磁盘未在中途被换卡；按镜像大小判断目标卡容量是否足够。
- Windows 下写盘期间暂停自动挂载与 Shell 硬件检测服务，写完恢复；锁卷后再做原始扇区写入。
- 「只修复引导结构」只写 GPT 结构区域，不写入任何分区的数据区，有逐字节测试断言。

---

## 3. 怎么用

### 3.1 直接运行（推荐）

双击 `BananaLinuxFlasher.exe` 即可，免装 Python。桌面已有 `BananaLinux Flasher` 快捷方式。

### 3.2 从源码运行

需要带 tkinter 的 Python（本机为系统 Python 3.12，自带 Tk 8.6；不要使用缺少 `init.tcl` 的精简运行时）：

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" flash_banana.py
```

### 3.3 操作步骤

1. **选择机型**：第 1 步确认掌机机型；使用本地镜像时点「选择本地镜像 …」，选下好的 `banana-rgds-plus.img.gz`（或已解压的 `.img`），等状态栏显示「检查通过」。
2. **选择磁盘**：插入 TF 卡，点「刷新」，在下拉列表中选中目标卡（系统盘会被标记为受保护，选不中）。
3. **擦除并刷机**：按钮变为「刷入本地镜像」（或「下载并刷机」）→ 确认破坏性写入 → Windows 下通过 UAC 提权 → 等待字节回读、GPT 结构校验、收尾复核全部通过，提示可以拔卡。

> 建议优先使用压缩包原样喂入：上游镜像就是 `.img.gz`，不占额外磁盘，也不需要先解压。

### 3.4 刷完黑屏了怎么办：修复引导链（U-Boot）

黑屏有两种可能，工具**先查更根本的那一种**：分区外 U-Boot 引导程序 → 再查分区表。

1. 第 1 步点「选择本地镜像 …」，选你**原来刷机用的那个** `.img.gz`（修复要对照镜像里正确的引导程序与分区表）。
2. 插卡、刷新、选中这块卡。
3. 点 **「修复引导链（U-Boot）」** → 确认 → 过 UAC。

工具按启动顺序回写：① 分区外引导链（idbloader + u-boot.itb，32 KiB–16 MiB）
② 保护 MBR、主表头、主条目表、备份表头、备份条目表。不动 `boot` /
`banana-root-a` / `banana-root-b` 的系统数据，完成后自动复验。修完直接插机开机。

---

## 4. 黑屏问题来历（本次加固背景，已按实测结论更正）

此前刷机后掌机黑屏，把卡与官方 0.7.0 镜像做逐扇区比对，结论是**只有一处坏，且是致命的**：

| 扇区 | 内容 | 是否一致 |
| --- | --- | --- |
| LBA0 | 保护 MBR | ✅ 一致 |
| **LBA1** | **GPT 主表头** | ❌ **不一致（唯一损坏处）** |
| LBA2 / LBA3 | 主条目表 | ✅ 一致 |
| LBA1212423 | 备份条目表 | ✅ 一致 |
| LBA1212455 | 备份表头 | ✅ 一致 |

表头字段对比点了题：镜像 `entries_lba=2`，卡上 `entries_lba=18733`（指向旧固件遗留的
乱码表，条目名与起止 LBA 全非法）；而两边条目 CRC 都是 `0x5BB78720`，**说明真正的分区
内容没坏，只是表头指错了地方**。`root-a` 的 squashfs 魔数 `hsqs` 正常、三个抽样窗口
逐字节一致，`extlinux.conf` 的内核 / dtb / `root=PARTLABEL` 也全对。

所以黑屏既不是镜像坏、也不是写入不完整、更不是上游 0.7.0 实机不兼容，而是**写盘收尾
阶段分区表指针被改写**。v2.3.0 的四道防线就是照这个根因加的。

另有两点仍然成立：0.7.0 的新卡镜像发布前只在 QEMU 里跑过、未做掌机实机启动验证；
`SHA256SUMS-rgds(-plus).txt` 只含 `.update.tar` 的校验值、不含 `.img.gz`。

### 重新刷机前的注意事项

- 这份 0.7.0 镜像哈希与官方一致，可以继续使用；重刷时等字节回读、GPT 校验、收尾复核都通过再拔卡。
- 若三项校验全通过仍黑屏，才考虑上游 0.7.0 实机兼容问题：切换 `BANANA-BOOT/extlinux/extlinux.conf` 的 `DEFAULT a` / `DEFAULT b` 槽位排查，或换一张可靠 TF 卡，必要时回退 0.5.0 干净卡镜像（0.6.0 / 0.6.0.1 仅 Wi-Fi OTA，无新卡镜像）。
- 不要把 `.update.tar` 当卡镜像写；它是 OTA 升级包，不是整盘镜像。

---

## 5. 测试

`tests/` 下脚本都不触碰真实磁盘：

| 脚本 | 作用 |
| --- | --- |
| `gpt_test.py` | 引导链 + GPT 专项：合成镜像 + 内存假设备，验证一致放行、idbloader/u-boot.itb 被清空或改字节被拒（先于 GPT 报出）、坏表头被拒、备份缺失被拒、清零只清 GPT、修复不碰数据区。 |
| `smoke_test.py` | gzip 魔数识别、尺寸推算、流式读取（`.img` 与 `.img.gz` 都验）。 |
| `validation_test.py` | 预检与回读专项：合法镜像放行（含多段拼接 gzip）；截断 gzip、错误分区布局被拒；回读对一致拷贝放行、对被篡改的卡报错并给出偏移。 |
| `e2e_local_image_test.py` | 把 `wipe_device` / `flash_device` / 提权替换成桩，跑完整 `FlashWorker`，确认「没有下载、字节完全一致、事件以 done 收尾」。 |
| `gui_smoke_test.py` | 真实建窗，点一遍控件（需要 Tk）。 |

运行示例：

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" tests\gpt_test.py
```

---

## 6. 重新打包 exe

`BananaLinuxFlasher.spec` 与 `docs/`（`banana.ico`、`banana.png`、`banana-sprite.png`、`fonts/`）、`BananaLinuxFlasher.manifest` 已在同目录。

```powershell
python -m pip install pyinstaller
pyinstaller --clean --noconfirm BananaLinuxFlasher.spec
```

- 产物：`dist\BananaLinuxFlasher.exe`，再覆盖到根目录 `BananaLinuxFlasher.exe`。
- 本次构建：PyInstaller 6.22.3 + Python 3.12。
- 打包结果（v2.4.1）：
  - 大小：12,317,037 字节
  - SHA-256：`5DB57B311C19830B2986DFC444D707538CC54CFFDDB3A52C54C31EDC1D8B4DE8`

---

## 7. 目录与文件

| 路径 | 说明 |
| --- | --- |
| `flash_banana.py` | 主程序（源码，汉化版）。 |
| `BananaLinuxFlasher.exe` | 打包好的可执行文件（根目录）。 |
| `BananaLinuxFlasher.spec` | PyInstaller 打包配置。 |
| `BananaLinuxFlasher.manifest` | Windows 清单（DPI 感知等）。 |
| `docs/` | 图标、精灵图与自带字体。 |
| `tests/` | 不碰真实磁盘的自动化测试脚本（含 `gpt_test.py`）。 |
| `local-image.patch` | 相对上游 main 的源码差异补丁。 |
| `README.md` | 项目快速说明。 |
| `黑屏诊断-GPT表头与改进方案.md` | 黑屏根因证据表与 P0/P1/P2 改进方案（含落地状态）。 |

---

## 8. 安全性说明

- 改造只涉及「镜像从哪来」和「写前 / 写后检查」，`wipe_device` / `flash_device` / Windows 原始扇区写入 / 卷锁定 / automount 暂停等底层流程沿用上游实现。
- 新增的 `verify_boot_chain` / `repair_boot_chain_from_image` 只读写 LBA 64–32767（分区外引导链）；分区表只在**结构性不可引导**时才重写，已健康的卡（含系统首启扩展出的 `banana-data`）不会被回滚；`zero_gpt_regions` 只清 GPT、刻意不动引导链；任何分区的数据区都不写，`tests/gpt_test.py` 有逐字节断言。
- 目标盘校验（只列物理盘、拒绝系统盘、按镜像大小判断容量、写前 revalidate）保持原样。
- 本地文件这一路若解析不到官方校验和，预检会记录并打印文件 SHA-256，方便手动核对；镜像建议只从项目官方 release 下载。
- 未签名的 PyInstaller 单文件程序可能被 Windows Defender 或其他引擎误报（打包器启发式特征）；spec 已关闭 UPX 压缩、嵌入版本资源以降低误报概率，彻底解决需 Authenticode 代码签名。
