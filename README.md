# BananaLinux Flasher — 支持「本地镜像」并带写前校验 / 写后回读的改造版

基于上游 `jesussaves-dev/banana-linux-flasher`（`flash_banana.py`，main 分支）修改。
上游只能「从 GitHub 拉最新 release 再写卡」，这个版本多了一条离线路径：直接选本机
已经下载好的镜像；并在本地镜像这一路上补齐了写前完整性检查和写后回读校验。

当前版本 **v2.2.0**（界面已汉化为简体中文）。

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
3. 按钮变成 `刷入本地镜像`，点它 → 确认 → 过 UAC → 写完并通过回读校验后
   提示可以拔卡。

首选用压缩包原样喂进去：上游镜像就是 `.img.gz`，不占额外磁盘，也不需要先解压。

## 黑屏问题的来历（本次改造的背景，已按 0.7.0 复核更正）

上一版刷机后掌机黑屏，对照卡上内容与源镜像排查：

- 下载的 `banana-rgds-plus.img.gz` 经哈希核对**就是官方 v0.7.0 发布件**
  （SHA-256 `5d5e25ea…b93475`，与 v0.7.0 发布表一致），能完整解压到底，分区布局正确；
  文件里的 6 段 gzip 成员是该版本正常的打包方式，**不是损坏包**。
- 卡上 `root-a` 仍是另一套旧版 BananaOS 固件，boot 内核 / dtb 也与本次镜像不一致，
  说明上一次写卡没有把系统分区完整落到卡上。
- 旧版工具在本地镜像这一路上既不做写前完整性 / 结构检查，也没有写后回读校验，
  写入不完整被当成成功。
- 另一个背景：0.7.0 的新卡镜像发布前只在 QEMU 里跑过，没有在掌机上实机启动验证，
  实机开机兼容性存在上游未覆盖的风险。

v2.2.0 起：截断 / 错布局 / 误选 OTA 包的镜像在写卡前被预检拦下；写入不完整会在
回读步骤报错并给出不一致偏移。

### 重新刷机前的注意事项

- 这份 0.7.0 镜像哈希与官方一致，可以继续使用；重刷时优先等回读校验通过再拔卡。
- 若回读通过、卡上内容与镜像完全一致仍黑屏，再考虑上游 0.7.0 实机兼容问题：
  切换 `BANANA-BOOT/extlinux/extlinux.conf` 的 `DEFAULT a` / `DEFAULT b` 槽位排查，
  或换一张可靠 TF 卡，必要时回退 0.5.0 干净卡镜像（0.6.0 / 0.6.0.1 仅 Wi-Fi OTA，
  无新卡镜像）。
- 不要把 `.update.tar` 当卡镜像写；它是 OTA 升级包，不是整盘镜像。

## 安全性说明

- 只改了「镜像从哪来」和「写前 / 写后检查」，`wipe_device` / `flash_device` /
  Windows 原始扇区写入 / 卷锁定 / automount 暂停全部沿用上游实现。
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

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" tests\validation_test.py
```

## 重新打包 exe

`BananaLinuxFlasher.spec` 已放在同目录。`docs/`（`banana.ico`、`banana.png`、
`banana-sprite.png`、`fonts/`）和 `BananaLinuxFlasher.manifest` 已从上游仓库补齐，然后：

```powershell
python -m pip install pyinstaller
pyinstaller --clean --noconfirm BananaLinuxFlasher.spec
```

产物在 `dist\BananaLinuxFlasher.exe`。本次构建用的是 PyInstaller 6.22.3 + Python 3.12。
