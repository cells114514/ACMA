# ACMA — Windows VM Agent Desktop

[中文](#中文) · [English](#english) · [Controller](https://github.com/cells114514/ACMA-controller)

## 中文

ACMA 是面向 Windows 宿主机与 Windows 虚拟机的实验性本地 Agent。React 路线图与单一对话、Electron 桌面窗口、Deep Agents 任务编排、命令行/桌面双路径执行共用同一套任务和证据状态。

- 事件驱动任务队列、里程碑和证据/截图关联，暂停、结束及预算到期后询问继续。
- DeepSeek兼容模型接口、独立规划/验收思考策略及自适应执行策略。
- 客户机PowerShell完整命令与长期后台Shell，按ID查询增量输出和停止；无交互式stdin/TTY。
- Cua Driver桌面读取、鼠标/键盘动作、确定性元素检索及滚动；写后回读不等于语义目标必然完成。
- 本地历史/技能RAG、按需技能读取、成功后整理及版本修订、可编辑Soul与任务设定。
- 主任务与技能整理分别统计缓存命中率，保留合计token。

### 公开版本范围

这是经过脱敏的源码快照，不包含开发仓库历史、实际聊天/技能数据库、截图、日志、虚拟机镜像、API Key、SSH密钥或真实客户机绑定。内置用户/设备/地址均为虚构示例。`configs/guest.example.json`是说明示例，**不是自动配置加载入口**。部分早期脚本仍以固定身份校验，部署前必须将示例身份一致替换为自己的已核验VM/账户；原始开发环境的实机记录不代表你的机器已验收。未配置的示例VM不能用于执行。

此仓库尚未将Agent反向迁移到独立acma-controller包；内置控制层与公开Controller分开维护。独立Controller当前缺少本工程较新的通用命令/长期Shell及不绑定窗口输入接口，不要混用版本后直接覆盖客户机桥接。

### 本地界面

需要Windows、Python3.12、Node.js，以及用于控制任务的Hyper-V/Windows客户机。先在项目根目录准备独立环境：

```powershell
python -m venv runtime/deepagents/venv
.\runtime\deepagents\venv\Scripts\python.exe -m pip install -r requirements-console.lock.txt
cd web
npm ci --ignore-scripts
npm run build
cd ..\desktop
npm ci
npm test
npm run package
cd ..
pythonw scripts/acma_desktop.pyw
```

桌面包位于`runtime/desktop/ACMA-win32-x64/ACMA.exe`，整个目录一起保留。它复用当前项目后端环境，**不是可拷贝至任意电脑的完整安装器**。服务在线时复用；离线时由用户点击启动并完成Windows管理员确认。关闭窗口不停止后台任务，暂停/结束使用应用内按钮。原浏览器入口`scripts/acma_console.pyw`保留。

模型Key请在设置内保存，或由自己在本地配置`DEEPSEEK_API_KEY`；不在源码或issue中粘贴。Windows设置保存使用当前用户DPAPI。第三方Cua Driver须单独安装并核对其许可，未随仓库分发。客户机身份、SSH主机密钥固定及受保护桥接需要额外部署；本版不是一键虚拟机安装器。

本地检索模型为可选独立环境，参考`configs/knowledge.example.json`；默认关闭，不含模型权重。公开示例路径需要按自己的机器调整。

### 检查

```powershell
# 先构建web；后端协议/模拟测试不等于真实虚拟机验收
.\runtime\deepagents\venv\Scripts\python.exe -m unittest discover -s tests -q
cd web
npm test
cd ..\desktop
npm test
```

命令可能有副作用，超时或unknown后先核对原回执，不自动重发；命令工作目录不是权限沙箱。桌面应用只连接本机服务，不开放任意宿主Shell。请勿把本机服务暴露到公网。

## English

ACMA is an experimental local agent for a Windows host and Windows guest VM. It combines a React workflow map and continuous conversation, an Electron desktop window, Deep Agents orchestration, and shared command/desktop execution evidence.

Features include event-driven task routing, explicit pause/stop and time budgets, structured observation and screenshots, DeepSeek-compatible models, local history/skill retrieval, versioned skill learning, editable Soul/task profiles, durable guest PowerShell jobs, and separate cache metrics for task and skill-learning calls.

This repository is a **sanitized source snapshot**, not the private engineering Git history. No real API credentials, SSH material, local binding configuration, logs, screenshots, databases, model weights or VM images are included. Device/account/address examples are fictional; binding and deployment require adaptation and independent verification. The example guest JSON is documentation, not a supported automatic binding loader.

Follow the commands above to create the dedicated Python environment, build the web UI, then package the Electron window. The application reuses the project backend; it is not a self-contained VM installer. Closing its window leaves background work running. Generic background jobs accept a complete script and expose status/stop by ID, without interactive stdin/TTY.

The separate [ACMA-controller](https://github.com/cells114514/ACMA-controller) SDK is model-independent and maintained separately; this agent currently retains its built-in controller. Newer guest command/Shell and windowless input capabilities have not yet been ported to that SDK. Never replace guest bridge versions without compatibility checks.

Keep credentials local. Desktop and mock/protocol tests do not guarantee compatibility with every application or constitute live VM acceptance. Respect third-party licenses; Cua Driver is an external dependency. See [publication boundaries](PUBLICATION.md) and [third-party notices](THIRD_PARTY_NOTICES.md).
