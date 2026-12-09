# Branch Desk

本地 Git 开发工作台，在一个窗口中管理多个项目、分支和 worktree，完成差异审查、合并、提交与推送。

当前页面 `2026.12.09.2`，Windows 安装程序文件版本 `2026.12.9.2`。下方截图来自上一版 Windows 桌面应用连接 Branch Desk 自身的仓库。完整变更与验收见[开发与历史记录](docs/development-notes.md#202612092)。

![Branch Desk：真实项目的分支侧栏与批量合并菜单](docs/screenshots/windows-branch-overview.png)

## 功能

- **多项目管理**：登记本地 Git 仓库，快速切换项目；不因切换停止其他后台。
- **分支与 worktree**：在侧栏搜索、筛选分支，打开当前分支的工作区，查看同步与开发服务状态。
- **可视化合并**：确认来源与接收分支，查看待提交的差异；合并、提交和推送分别确认。
- **批量操作**：支持多对一合并、一对多同步，以及带预览的工作区与本地分支清理。
- **可选集成**：按需启动受支持的 Vite 或 Gradle / Spring Boot 服务，配置飞书，并按场景选择 Codex 或 DeepSeek Harness。

## 安装

### Windows 桌面版

需要 **Windows 10/11 x64**、[Git for Windows](https://gitforwindows.org/) 和 [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)。

1. 从 [GitHub Releases](https://github.com/Morningstar1217/branch-desk/releases/latest) 下载 Windows x64 安装包并运行。默认按当前用户安装，Python 和 .NET 随包提供。
2. 从桌面或开始菜单打开 **Branch Desk**。
3. 点击“添加项目”，选择已克隆到本机的 Git 仓库。已登记的项目可直接选择，再点“打开工作台”。

如未取得安装包，也可从源码运行。Windows 发行文件和验证范围见[Windows 发布验证说明](docs/发布验证说明.md#windows-20261292)。

### 从源码运行

需要 Python 3.9+、Git 2.38+ 和现代浏览器；Windows 另需 `psutil`。页面资源随源码提供，无需安装前端依赖。

```bash
git clone https://github.com/Morningstar1217/branch-desk.git
cd branch-desk
# Windows 运行下一行；macOS / Linux 可跳过
python -m pip install psutil
python server.py --repo "你的 Git 仓库绝对路径"
```

macOS / Linux 可将 `python` 换为 `python3`。

## 使用

1. 从左侧选择已有工作区的分支。分支尚未检出时，创建工作区须先确认。
2. 在右侧检查目标工作区和“来源分支”。执行“合并”前，工作台会检查目标分支的同名远端更新。
3. 合并后审查待提交的差异，再决定是否提交；推送必须另行预览和确认。

![Branch Desk：真实 main 分支的工作区、合并方向与独立提交按钮](docs/screenshots/windows-branch-workspace.png)

“刷新远端”获取 `origin` 的最新引用并重读列表；“批量合并”可选择合并或同步；“清理”在预览后才释放工作区或删除分支。

## 常见问题

| 问题 | 处理方式 |
| --- | --- |
| 找不到 Git，或项目无法添加 | 安装 Git for Windows，重启应用，选择含 Git 历史的仓库。直接解压的源码 ZIP 没有 Git 历史，不能替代 Git 克隆。 |
| 提示缺少 WebView2 | 安装 WebView2 Runtime 后重新打开应用。 |
| 重启当前项目或重新连接 | 先完成当前操作、保存编辑，再用“项目设置 → 重启当前工作台”。若需返回 Windows 启动页，请退出工作台窗口并重新打开 Branch Desk。 |
| 关窗后后台仍在运行 | 这是预期行为。Windows 可在启动页点击“关闭空闲后台”。业务服务需单独停止。 |
| Codex、DeepSeek Harness、飞书或开发服务不可用 | 检查对应工具、登录状态和项目配置；这些功能需要单独配置。 |

Windows 配置与日志位于 `%LOCALAPPDATA%\Branch Desk`。可[提交 Issue](https://github.com/Morningstar1217/branch-desk/issues)并附上版本、操作步骤和已脱敏的错误信息；请勿分享包含会话凭证的 URL。

更多说明：[Windows 使用与排障](docs/Windows使用与Codex排障手册.md) · [开发与历史记录](docs/development-notes.md)
