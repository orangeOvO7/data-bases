# Wallpaper Engine 订阅监测

Windows 命令行工具，记录订阅元数据和缩略图，比较本地目录及 Steam 公开详情。不会修改 Steam 订阅或备份壁纸内容。

## 运行

首次使用时双击 `Setup.cmd`，在项目内的 `.venv` 安装固定版本依赖。仓库附带 Windows x64 Python 3.11 的 Pillow 离线安装包，位于 `vendor/wheels`，离线安装会校验哈希。依赖不会安装到全局 Python。

其他受支持的 Python 版本可运行 `Setup.cmd --online` 从 PyPI 安装。

然后双击 `Run.cmd`，或在本目录打开终端运行 `.\Run.cmd`。

```bat
Run.cmd
Run.cmd --offline
Run.cmd --online
Run.cmd --mark-manual 1234567890
```

普通运行会询问是否向 Steam 官方查询条目 ID、作者公开资料和缩略图。选择 N 可仅检查本地。首次运行默认建立备份，后续显示比较结果并询问是否覆盖。确认手动取消的条目可用 `--mark-manual` 清除，支持多个 ID。

默认 Steam 和备份目录由 `settings.json` 配置。命令行的 `--steam-root`、`--data-dir` 可临时覆盖。

## 备份与判断

- 当前有效列表保存在备份目录的 `backup/catalog.json`，包含标题、作者、时间和缩略图路径。
- `backup/已失效` 保存 Steam 公开接口返回不可用的疑似失效条目，隐私变化也可能导致此结果。
- `backup/待确认` 保存已不在订阅列表且原因不明的条目。Steam 日志无法可靠判断是谁取消订阅。
- 订阅仍存在但本地目录消失会单独报告。网络失败不会被认定为失效。手动确认取消的条目会从备份中移除。
- `记录` 保存确认覆盖后的检查摘要。备份只含元数据和缩略图，无法恢复壁纸内容。

## 每日提醒

安装或调整任务可运行 `Install-Daily.cmd`，默认本地时间 09:00。自定义时间可运行 `Install-Daily.cmd --time 20:30`。卸载使用 `Remove-Daily.cmd`，不会删除备份。

任务使用项目内虚拟环境的 Python，当前 Windows 用户登录时才弹窗。确认运行后先检查，再询问是否覆盖。移动项目或重建虚拟环境后请重新安装任务。

## 测试

在本目录运行 `.venv\Scripts\python.exe -m unittest discover -s tests -v`。
