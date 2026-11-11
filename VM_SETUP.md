# 虚拟机连接设置 / VM connection settings

1. 在Windows宿主机准备已有Hyper-V Windows VM。桌面应用仍复用当前项目Python服务。
2. 打开设置中的“虚拟机连接”，点击读取列表并选择VM；列表读取不会创建、启动、停止或修改VM。
3. 填写客户机本地账户、计算机名、客户机工作目录及宿主机SSH资料目录。不填写客户机密码、API Key或私钥正文。
4. SSH资料目录应来自自己的桥接部署，包含connection.json、受限SSH密钥及known_hosts。校验会比较VM/账户/计算机名、用户SID、资料目录边界、私有客户机IP及固定主机密钥，但不执行远程命令。缺少资料时可先保存VM身份，仅宿主Hyper-V功能具备基础配置；命令/桌面仍不可用。
5. 保存为本机configs/guest.local.json，重载服务后生效。活动任务、可继续/等待中的任务、未决动作、未结束的后台Shell或VM生命周期操作必须先核对结束。待重载期间不接收新任务，避免误操作旧VM。
6. 新VM使用独立执行目录，不复用旧VM的动作/回执队列；历史对话保留。不要将旧任务带到不同VM继续。

工作目录必须与客户机受保护binding.json的guest_workspace及实际目录一致。独立Controller的prepare_guest.ps1可为自己的环境生成该字段；不要盲目覆盖既有受保护注册或自动修改认证。原开发VM的无密码登录设置不是项目要求，应用不修改登录策略。

保存的身份/路径是本机配置，不直接注入模型提示词，也不提交源码；正常任务观察可能返回实际环境信息。Git忽略本地配置不是绝对防泄露措施，发布前仍需检查暂存内容。

English: Select an existing Hyper-V VM in Settings → VM connection, enter the local guest account/computer/workspace and host SSH-material directory, then validate/save. No password or key content is entered. The configuration is local-only and takes effect after a service reload. Finish or reconcile outstanding tasks, Shells and operations before rebinding. New VMs use isolated execution queues. Guest bridge deployment, matching workspace and SSH host-key pinning remain prerequisites, not automatic effects of saving the form.
