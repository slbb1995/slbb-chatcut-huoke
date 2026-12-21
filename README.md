# slbb-chatcut-huoke

通过 WorkBuddy、豆包工作、Codex 等宿主调用 ChatCut，精剪口播与讲解视频。当前版本：**v3.1.1**。

**仅限个人非商业使用。商业获客、企业使用、收费代剪、付费培训或其他商业用途，须另行取得明确书面授权。** 本项目公开可下载，不是允许自由商用的开源项目；详见 [LICENSE](LICENSE)。

## 安装

把下面这段交给你使用的 AI 宿主：

```text
请安装 https://github.com/slbb1995/slbb-chatcut-huoke 中的 slbb-chatcut-huoke Skill。
先阅读 README 和 LICENSE；完整安装仓库内 slbb-chatcut-huoke 文件夹，保留参考文档、脚本、许可、测试和内置音乐。
如果已有同名 Skill，先备份，并保留我的行业词表和已确认配置；不要创建第二套活跃副本。
安装后检查能否读取 Skill，并实际验证 ChatCut 客户端连接，分别告诉我安装和连接结果。
```

也可以[下载完整 v3.1.1 安装包](https://github.com/slbb1995/slbb-chatcut-huoke/releases/download/v3.1.1/slbb-chatcut-huoke-v3.1.1.zip)，在宿主支持的 Skill 导入入口导入，或使用解压后的同名文件夹。校验文件见 [Release](https://github.com/slbb1995/slbb-chatcut-huoke/releases/tag/v3.1.1)。

打开并登录 ChatCut，确认宿主能调用客户端工具。首次使用建议提供行业和客户术语。主口播必需，文案、实拍 B-Roll、音乐可选；不限时长，默认 1.15 倍速、竖屏 1080P/30fps。先看开头约 30 秒预览，再看全片预览，确认后导出单文件成片。

## 反馈、贡献与授权

- Bug、建议：[提交 Issue](https://github.com/slbb1995/slbb-chatcut-huoke/issues/new)，说明宿主、Skill/ChatCut 版本、复现步骤和错误信息；不提交账号密钥或客户隐私素材。
- 已有具体修正：Fork 仓库，在分支修改后向本仓库 main [提交 PR](https://github.com/slbb1995/slbb-chatcut-huoke/compare)。请说明解决的问题和验证结果；由维护者审核合并。提交内容须有权贡献并符合本项目许可。
- 商业授权：[联系维护者](https://github.com/slbb1995/slbb-chatcut-huoke/issues/new)，说明主体及用途；公开下载或发出申请不等于获得授权。

[完整规则](slbb-chatcut-huoke/SKILL.md) · [快速上手与脚本说明](slbb-chatcut-huoke/README.md) · [离线测试](slbb-chatcut-huoke/tests/README.md) · [更新日志](slbb-chatcut-huoke/CHANGELOG.md)

已通过 38 项离线脚本门禁回归测试，并沿用已验证的 Codex 调用 ChatCut 真实口播剪辑流程；未声明 WorkBuddy、豆包工作均已完成同等全量测试。源程序、源媒体及第三方服务仍适用各自条款。
