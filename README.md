<p align="center">
  <img src="web/icon-512.png" alt="Codex Remote 图标" width="96" height="96">
</p>

<h1 align="center">Codex Remote</h1>

<p align="center"><strong>用手机继续 Ubuntu 上的 Codex 对话</strong></p>
<p align="center">查看任务进度，处理审批，收发项目文件。</p>

<p align="center">
  <a href="README-部署.md">从零部署</a> ·
  <a href="INSTALL.md">安装与排错</a> ·
  <a href="dist/codex-phone_0.2.7_all.deb">下载 Ubuntu 安装包</a>
</p>

## 手机上能做什么

| 功能 | 使用场景 |
| --- | --- |
| 继续对话 | 打开已同步的 Codex 对话，查看输出或发送后续指令。 |
| 查看进度和处理审批 | 查看任务状态，批准或拒绝待处理的操作，必要时中断任务。已打开的 VS Code 对话需接入审批与中断桥。 |
| 双向传文件 | 从手机上传附件给 Codex，也能把电脑上的指定成品下载到手机。 |
| 接收通知 | 中转启用 Web Push 后，可在手机上接收审批和任务状态通知。iPhone 可用添加到主屏幕的网页开启通知。 |

手机通过浏览器访问你部署的 HTTPS 中转站，Ubuntu 上的连接器负责接入本机 Codex。每台电脑使用自己的 Codex 登录、对话历史和项目目录，并单独与中转站配对。

## 选择安装方式

| 你的情况 | 从这里开始 |
| --- | --- |
| 第一次使用，需要搭建 HTTPS 中转站 | 打开[从零部署指南](README-部署.md)，填写服务器和手机入口信息，再把部署指令交给 Codex。 |
| 已有手机控制台，要接入或更换 Ubuntu 电脑 | 按下方步骤安装、配对，也可以复制安装指令交给 Codex。 |
| 想手动安装、接入 VS Code 或排查问题 | 查看[安装与排错手册](INSTALL.md)。 |

## 接入一台 Ubuntu 电脑

在要接入的电脑上，以平时使用 Codex 的 Ubuntu 用户操作。先确认 Codex CLI 已安装、已登录，并且当前用户的桌面密钥环可以解锁。

1. 下载项目并安装连接器。

   ```bash
   git clone https://github.com/wnagyu-web/codex-remote.git
   cd codex-remote
   sha256sum -c SHA256SUMS
   sudo apt install ./dist/codex-phone_0.2.7_all.deb
   ```

2. 在手机控制台登录，打开「管理设备 → 添加电脑」获取一次性配对码。回到 Ubuntu，输入手机控制台的 HTTPS 地址，按终端提示输入配对码。

   ```bash
   read -r -p '手机控制台 HTTPS 地址：' RELAY_URL
   codex-phone pair "$RELAY_URL" --name '我的 Ubuntu'
   systemctl --user daemon-reload
   systemctl --user enable --now codex-phone.service
   systemctl --user is-active codex-phone.service
   ```

3. 在手机的设备列表中确认电脑在线，打开一条已同步的对话试发消息。要从电脑发文件到手机，请安装随包提供的 `codex-phone-files` 技能。要在已打开的 VS Code 对话里从手机审批或中断，请配置审批桥。两项都可按[安装与排错手册](INSTALL.md)操作。

<details>
<summary><strong>也可以把安装交给 Codex</strong></summary>

在目标 Ubuntu 电脑上用 Codex 打开项目目录，复制下方指令。

```text
请按 INSTALL.md 将当前项目接入我现有的手机控制台，并实际执行安装、配对和验证。

先校验 SHA256SUMS，检查本机的 Codex CLI、登录状态和桌面密钥环。从 dist/ 安装 Ubuntu 连接器，并安装包内的 codex-phone-files 技能。如果这台电脑已经配对，先核对中转地址并保留可用配置。

如果需要配对，请启动终端交互，让我填写手机控制台 HTTPS 地址，并从「管理设备 → 添加电脑」获取一次性配对码后在终端输入。登录、解锁和系统授权也通过对应界面操作。

如果我在用 VS Code，请检查实际使用的配置，备份设置并按 INSTALL.md 接入审批和中断桥。等当前任务结束后再重载窗口。

最后启用并检查 codex-phone 用户服务，验证连接器是否连上中转，告诉我设备名和已实测的功能。需要在手机上确认的项目请单独指出。
```

</details>
