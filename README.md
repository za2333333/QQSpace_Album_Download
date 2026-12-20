# QQSpace_Album_Download

> 适用平台：macOS

QQ 空间相册照片异步下载工具，使用 Python + PySide6 构建桌面界面，通过 Selenium 驱动 Chrome 登录 QQ 空间并异步下载相册照片。

## 功能

- 三步式 PySide6 图形界面：阅读注意事项 → 选择存储路径并输入 QQ 账号 → 打开 Chrome 登录 QQ 空间。
- 通过 Selenium 打开 Chrome 登录 QQ 空间，获取相册列表、Cookie 与 g_tk。
- 使用 asyncio + aiohttp 异步获取照片列表并下载照片，按相册分目录保存。
- 运行日志写入 `./log`，临时相册数据写入 `./data`。

## 依赖

- Python 3
- PySide6
- selenium
- beautifulsoup4
- aiohttp
- aiofiles
- Chrome 浏览器及对应版本的 ChromeDriver

`draft.py` 为旧草稿版本，另外使用了 `easygui`。

## 运行方式

在项目根目录执行：

```bash
python main.py
```

请从项目根目录启动，界面与资源路径按当前工作目录加载。

## 原仓库路径

`za2333333/ZA_Library` 的 `My_Case/QQSpace_Album_Download`

## 注意事项

- 主要面向 macOS 使用场景；通过 Selenium 打开 Chrome 登录 QQ 空间，需要本机已安装 Chrome 与可用的 ChromeDriver。
- 运行时会自动创建 `./data` 和 `./log` 目录；下载流程开始时会清空并重建 `./data`，请勿把重要文件放在其中。
- 程序使用你输入的 QQ 账号并读取浏览器 Cookie 访问 QQ 空间接口，请勿把 Cookie、日志或下载数据提交到仓库（`.gitignore` 已忽略 `data/`、`photo/`、`log/`）。
- `draft.py` 是旧草稿，且含硬编码的本机路径，仅作参考；正式入口为 `main.py`。
- 照片保存路径由界面中选择的存储目录决定，请确保磁盘空间充足，并遵守相关服务条款。
