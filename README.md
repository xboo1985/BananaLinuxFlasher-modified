# BananaLinux Flasher — 支持「本地镜像」并带写前校验 / 写后回读的改造版

基于上游 `jesussaves-dev/banana-linux-flasher`（`flash_banana.py`，main 分支）修改。
上游只能「从 GitHub 拉最新 release 再写卡」，这个版本多了一条离线路径：直接选本机
已经下载好的镜像；并在本地镜像这一路上补齐了写前完整性检查和写后回读校验。

当前版本 **v2.4.1**（简体中文界面，分区外 U-Boot 引导链优先 + GPT 结构性加固 + 引导链修复）。

**v2.4.1 变更**：修正上一版 GPT 校验的误判——把「与镜像逐字节相同」改成「结构性可引导」，
并让修复只补引导链、不重写已经健康的分区表。此前对**系统首启后**的卡（多出一个
`banana-data` 数据分区）会误判为坏卡，执行修复会把分区表回滚、抹掉该数据分区。

## 改了什么

镜像来源拆成了两条路，写盘、擦除、提权（UAC）这些底层流程沿用上游实现：

- **本地镜像按钮**：第 1 步新增 `选择本地镜像 …`（选文件）和 `清除`（回到下载模式）。
- **格式自适应**：`.img.gz` 照旧流式解压，`.img` 直接读；判断依据是 gzip 魔数
  （`1f 8b`），不是扩展名，改后缀也不会误判。
- **不再强制联网**：选本地文件后完全跳过 release 查询和下载，断网也能写卡。
- **机型猜选**：按文件名自动预选机型——`banana-rgds-plus.*` → RG DS Plus，
  `banana-rgds.*` → RG DS，`banana-retroid-pocket-classic.*` → Retroid Pocket Classic；
  认不出来就保持手选。

### 写前镜像预检（v2.1.0 新增，选中文件后、写卡之前执行）

选好本地文件后后台先跑一遍预检，不通过就直接拦下，**不会碰卡**：

- **解压到底并校验 CRC**：gzip 一路解到结尾，中途损坏 / 截断（下载不完整）直接报错。
- **多段 gzip 属于正常**：官方镜像可能由多段拼接的 gzip 成员打包（0.7.0 即如此），
  预检只确认整条流能干净解压到底，不按「成员数 > 1」误判。
- **结构检查**：解压出的磁盘镜像必须是 GPT，且包含 `boot` 和 `banana-root-a` 分区；
  把 `.update.tar` OTA 包、文档、下载占位文件误选进来会被拦下。
- **体积下限**：解压后不足 96 MiB 视为错误文件。
- **校验和对照**：若当前机型能解析到官方 release 的 SHA-256，本地文件哈希不一致会
  拒绝写卡。

### 写后回读校验（v2.1.0 新增）

写完之后把卡重新读一遍，和镜像逐字节比对：

- 写入中途中断、卡故障、写卡过程中被拔出，都会在这一步以明确报错暴露，
  而不是插回掌机才表现为黑屏。
- 比对到的第一个不一致偏移会写进错误信息。
- 联网下载路径同样走这道回读校验。

### 分区外 U-Boot 引导链（v2.4.0 新增，**优先级高于分区表**）

RK3568 的启动是**三段式**，前两段完全在分区之外，且发生在读分区表之前：

| 阶段 | 位置 | 内容 | 签名 |
| --- | --- | --- | --- |
| BootROM | LBA 64（32 KiB） | idbloader：DDR 初始化 + SPL | `RKNS` |
| SPL | LBA 16384（8 MiB） | u-boot.itb（FIT 镜像） | `d00dfeed` |
| U-Boot | 读 GPT | 找到 `boot` / `banana-root-a` | — |

所以顺序是：**U-Boot 在 GPT 之前**。GPT 坏了，U-Boot 照样能起；U-Boot 坏了，连 U-Boot 都起不来。任何只看分区的检查都看不见这两段——这就是为什么必须优先校验它们：

- **预检断言签名**（`check_boot_chain_magic`）：选中的镜像 LBA 64 必须是 `RKNS`、LBA 16384 必须是 FIT 头，否则直接拦下，不碰卡。
- **写后逐字节校验**（`verify_boot_chain`）：比对 LBA 64–32767（32 KiB–16 MiB 整段），先查签名再查字节；报错直接说是 idbloader 还是 u-boot.itb 坏了，并点明「分区表再好也救不了」。
- **修复顺序 U-Boot 优先**（`repair_boot_chain_from_image`）：先回写引导链；分区表只在
  它确实不能引导时才重写（判据见下节），**已经正常的卡不会被回滚**。
- **收尾复核同样两段都查**：任一被改写都自动从镜像重建。

### GPT 结构加固（v2.3.0 新增）

逐字节回读只证明字节落对了，**不能证明卡能被引导**。实测发现：写完的卡可以整盘字节
完全正确，但 LBA1 的 GPT 主表头仍指向一个旧固件遗留的分区表位置（`entries_lba=18733`
而不是 `2`），掌机 bootloader 因此找不到 `boot` / `banana-root-a`，表现为开机黑屏。

- **写盘前清零 GPT 结构扇区**：`diskpart clean` 只删分区表，不清表头。写盘前先把
  保护 MBR / 主表头 / 主表 / 备份表精确清零，掐掉旧表残留的可能（**只清 GPT，不动引导链**——
  清掉 U-Boot 一旦写入中断就真的无法启动）。
- **写后 GPT 结构强校验**：独立解析两套 GPT，判据按「**这张卡能不能被引导**」而不是
  「和镜像字节完全一样」：

  | 检查项 | 判据 |
  | --- | --- |
  | 保护 MBR | 有 `0x55AA` 签名 + 有 `0xEE` 保护记录（覆盖范围可因卡更大而变） |
  | 主表头 `entries_lba` | **必须等于镜像**（黑屏就是它被指错位置） |
  | 卡自身 GPT | 主/备表头与条目表 CRC 自洽，`entries_lba ≥ 2` |
  | 镜像里的分区 | 每个都在卡上存在，且起止 LBA 一致 |
  | 卡上多出的分区 | 只提示、不删除 |

  这样区分是必要的：BananaOS 首次开机会**合法地**把 GPT 扩展到整卡，并新建
  `banana-data` 数据分区（`alt_lba`、`last_usable`、条目 CRC、MBR 里 `0xEE` 的长度都会变）。
  按「逐字节等于镜像」判定会把这种**完全健康**的卡判成坏卡，修复时把 3 分区表写回去，
  反而**抹掉用户的数据分区**。v2.4.1 修掉了这个误判。
- **收尾复核 + 自动自愈**：裸设备句柄关闭后 Windows 会立刻重新挂载卡，某个挂载动作
  可能把缓存里的旧表头回写覆盖。工具在关闭句柄后等 2 秒再读一遍；若已被改写，
  自动从镜像重建并复验。
- **「修复引导链（U-Boot）」按钮**：见下节。

## 卡刷完黑屏了怎么办

黑屏有两种可能，工具会**先查更根本的那一种**：U-Boot 引导程序（分区外）→ 再查分区表。

1. 第 1 步选你**原来用的那个** `.img.gz`（修复要对照镜像里正确的引导程序与分区表）。
2. 插卡、刷新、选中这块卡。
3. 点 **`修复引导链（U-Boot）`** → 确认 → 过 UAC。

工具按启动顺序处理：① 分区外引导链（idbloader + u-boot.itb，32 KiB–16 MiB）
② 分区表——**只在它确实不能引导时**才重写。分区表已可引导时只补引导链，
`boot` / `banana-root-a` / `banana-root-b` 以及系统自建的 `banana-data` 全部原样保留。
完成后自动复验，修完直接拔卡开机。


## 怎么用

**直接双击 `BananaLinuxFlasher.exe`**（已打包好，免装 Python）。桌面上也有
`BananaLinux Flasher` 快捷方式。

也可以跑源码（需要带 tkinter 的 Python）：

```powershell
# 用系统 Python（本机是 3.12，自带 tkinter），不是任何精简运行时
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" flash_banana.py
```

1. 第 1 步点 `选择本地镜像 …`，选你下好的 `banana-rgds-plus.img.gz`
   （或已解压的 `.img`）；等状态栏显示 `检查通过`。
2. 插卡、`刷新`、选中卡（系统盘会被标记为受保护，选不中）。
3. 按钮变成 `刷入本地镜像`，点它 → 确认 → 过 UAC → 写完后依次通过字节回读、
   **分区外引导链校验**、GPT 结构校验和收尾复核才提示可以拔卡。

只想修引导（卡已经刷好但黑屏）就点 `修复引导链（U-Boot）`，见上一节。

首选用压缩包原样喂进去：上游镜像就是 `.img.gz`，不占额外磁盘，也不需要先解压。

## 黑屏问题的来历（本次改造的背景，已按实测结论更正）

上一版刷机后掌机黑屏，把卡上内容与官方 0.7.0 镜像做了逐扇区比对，结论是
**只有一处坏，且是致命的**：

| 位置 | 结果 |
| --- | --- |
| LBA0 保护 MBR | 一致 |
| **LBA1 GPT 主表头** | **不一致 — 唯一损坏处** |
| LBA2/LBA3 主条目表 | 一致 |
| LBA1212423 备份条目表 | 一致 |
| LBA1212455 备份表头 | 一致 |

表头字段对比说明了问题：镜像 `entries_lba=2`，卡上 `entries_lba=18733`——指向旧固件
遗留的乱码表，条目名和起止 LBA 全非法。而两边的条目 CRC 都是 `0x5BB78720`，**说明真正
的分区内容没坏，只是表头指错了地方**。`root-a` 的 squashfs 魔数 `hsqs` 正常，1 MiB /
64 MiB / 200 MiB 三个抽样窗口逐字节一致，`extlinux.conf` 里的内核、dtb、`root=PARTLABEL`
也全部正确。

所以黑屏不是镜像坏、不是写入不完整，也不是上游 0.7.0 实机不兼容，而是**写盘收尾阶段
分区表指针被改写**。v2.3.0 的四道防线就是照这个根因加的。

另外两点仍然成立：0.7.0 的新卡镜像发布前只在 QEMU 跑过、未做掌机实机启动验证；
`SHA256SUMS-rgds(-plus).txt` 只含 `.update.tar` 的校验值、不含 `.img.gz`。


## 安全性说明

- 只改了「镜像从哪来」和「写前 / 写后检查」，`wipe_device` / `flash_device` /
  Windows 原始扇区写入 / 卷锁定 / automount 暂停全部沿用上游实现。
- 新增的 `verify_boot_chain` / `repair_boot_chain_from_image` 只读写 LBA 64–32767
  （分区外引导链）与 5 处 GPT 结构；`zero_gpt_regions` 只清 GPT、刻意**不动**引导链。
  分区的数据区一律不写——`gpt_test.py` 里有逐字节断言。
- 目标盘校验（只列物理盘、拒绝系统盘、按镜像大小判断容量、写前 revalidate）保持原样。
- 本地文件这一路若解析不到官方校验和，预检会记录并打印文件 SHA-256，方便手动核对；
  镜像建议只从项目官方 release 下载。

## 测试

`tests/` 下脚本都不碰真实磁盘：

- `smoke_test.py` — gzip 魔数识别、尺寸推算、流式读取（`.img` 与 `.img.gz` 都验）。
- `gui_smoke_test.py` — 真实建窗，点一遍新增控件（需要 Tk）。
- `e2e_local_image_test.py` — 把 `wipe_device` / `flash_device` / 提权替换成桩，跑完整
  `FlashWorker`，确认「没有下载、字节完全一致、事件以 done 收尾」。
- `validation_test.py` — 预检与回读专项：合法镜像放行（含多段拼接 gzip）；截断 gzip、
  错误分区布局被拒；回读对一致拷贝放行、对被篡改的卡报错并给出偏移。
- `gpt_test.py` — 引导链 + GPT 结构专项：合成镜像 + 内存假设备，验证一致放行、
  **idbloader 被清空被拒（并优先报出）**、u-boot.itb 坏一字节被拒、`entries_lba`
  指向乱码被拒、主条目表被改一字节被拒、备份表头缺失被拒、`zero_gpt_regions` 只清
  GPT 不动引导链与数据区、`repair_boot_chain_from_image` 能把引导链与表头一起修好
  且**逐字节确认系统数据未被改动**；另有两条针对误判的用例：**系统首启扩展过的卡
  必须判为健康**（`extra_parts == ["banana-data"]`）、**修复这种卡时表头字节不动**；
  以及保护 MBR 被系统改写（`0xEE` 记录变长）应放行、MBR 签名被破坏应拒绝。

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" tests\gpt_test.py
```

## 重新打包 exe

`BananaLinuxFlasher.spec` 已放在同目录。`docs/`（`banana.ico`、`banana.png`、
`banana-sprite.png`、`fonts/`）和 `BananaLinuxFlasher.manifest` 已从上游仓库补齐，然后：

```powershell
python -m pip install pyinstaller
pyinstaller --clean --noconfirm BananaLinuxFlasher.spec
```

产物在 `dist\BananaLinuxFlasher.exe`。本次构建用的是 PyInstaller 6.22.3 + Python 3.12。
