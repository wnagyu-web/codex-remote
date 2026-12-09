# Codex Remote 安装与迁移参考

默认安装入口见 [README-部署.md](README-部署.md)（从零部署）或 [README.md](README.md)（沿用中转、换电脑）。本页提供 Codex 执行安装时要查阅的详细命令，也适合希望手动安装或排错的人。

这是可独立复制的 0.2.7 部署快照。目录包含 Ubuntu 安装包、手机网页、中转服务、VS Code 审批与中断桥、文件分享技能和回归测试。

## 换 Ubuntu 电脑，继续用现有中转

在新电脑以日常登录的 Ubuntu 用户操作。先安装并登录当前版本的 Codex CLI，确认终端能找到 `codex`，再把这个项目目录复制过去。目标机器需要有能解锁的桌面密钥环。

1. 在项目目录安装连接器。

   ```sh
   sudo apt install ./dist/codex-phone_0.2.7_all.deb
   codex --version
   command -v codex-phone
   ```

2. 在手机控制台用原来的 PIN 登录，从「管理设备 → 添加电脑」生成一次性配对码。复制手机控制台正在使用的 HTTPS 地址，在新电脑执行下面的命令，按提示输入配对码。

   ```sh
   read -r -p '手机控制台 HTTPS 地址：' RELAY_URL
   codex-phone pair "$RELAY_URL" --name 新Ubuntu电脑
   systemctl --user daemon-reload
   systemctl --user enable --now codex-phone.service
   systemctl --user is-active codex-phone.service
   ```

   要使用不同的 Codex 可执行文件，可以给 `codex-phone pair` 加 `--codex /path/to/codex`。配对和运行服务用同一个 Ubuntu 用户。

3. 在手机控制台确认新设备在线。已有 Codex 对话会从新电脑本地同步。要在特定项目里新建对话，可以先登记目录。

   ```sh
   codex-phone project 示例项目 /path/to/project
   codex-phone task 示例项目 '读取 README，确认当前项目。'
   ```

   各设备的 Codex 登录、聊天历史和项目文件保存在各自的电脑上。复制这个目录后，新电脑需要单独登录和配对。

### 在 VS Code 里接入原生审批和中断

如果在已打开的 VS Code Codex 对话中需要从手机审批或中断，打开**当前使用的 VS Code 配置**的用户设置 JSON，加入这个设置。先等正在运行的任务结束，再在命令面板执行 `Developer: Reload Window`。

```json
{
    "chatgpt.cliExecutable": "/usr/lib/codex-phone/desktop_approval.py"
}
```

安装包中的启动器默认在当前用户的 `~/.vscode/extensions` 里查找 Codex 扩展可执行文件。若 VS Code 使用独立配置或自定义扩展目录，请以实际扩展内的 Codex 二进制文件为准，在本机启动器中设置 `CODEX_PHONE_DESKTOP_CODEX`，并让该配置的 `chatgpt.cliExecutable` 指向这个启动器。例如，将下面的脚本保存为可执行文件，替换第一条路径。

```sh
#!/bin/sh
export CODEX_PHONE_DESKTOP_CODEX=/path/to/active/codex
exec /usr/lib/codex-phone/desktop_approval.py "$@"
```

### 双向文件、听写和手机通知

- 在已同步的对话点「＋」选择文件。跟文字一起发后，Ubuntu 收齐附件就会提交同一条指令。
- 想让 Codex 从电脑发回指定成品，在新电脑安装随包提供的文件分享技能。之后可以在对话里明确说「把这个文件发给我」。

  ```sh
  mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills/codex-phone-files"
  install -m 644 /usr/share/codex-phone/skills/codex-phone-files/SKILL.md \
    "${CODEX_HOME:-$HOME/.codex}/skills/codex-phone-files/SKILL.md"
  ```

  也可以在电脑上用 `codex-phone share --thread <对话编号> -- /path/to/file` 发指定文件。手机点卡片上的下载，传完再点「保存到手机」。接收目录可用 `codex-phone file-dir` 配置。

- 手机输入框的麦克风使用浏览器听写。要用 iPhone 锁屏通知，可将网页添加到主屏幕，从主屏幕打开后选择「启用通知」，中转需启用 Web Push。

### 验证连接

如果设备没有出现，先检查 `systemctl --user status codex-phone.service` 和 `journalctl --user -u codex-phone.service -n 40 --no-pager`。常见原因是配对码过期、电脑密钥环未解锁或 Codex 尚未登录。若手机能看见任务但原生审批不出现，检查刚才设置的是当前 VS Code 配置，并确认该窗口已重载。

## 在另一台服务器新建 HTTPS 中转

如果沿用现有中转，可以跳过本节。以下命令在新服务器的项目目录运行，需要已配置的公网 HTTPS 地址和可用的反向代理。

```sh
getent passwd codex-phone-relay >/dev/null || sudo useradd --system --user-group --no-create-home codex-phone-relay
sudo install -d -m 0755 /opt/codex-phone-relay
sudo cp -R relay.py transfers.py web dist packaging /opt/codex-phone-relay/
sudo install -d -m 0700 -o codex-phone-relay -g codex-phone-relay /var/lib/codex-phone-relay
sudo install -m 0644 packaging/codex-phone-relay.service /etc/systemd/system/
sudo runuser -u codex-phone-relay -- /usr/bin/python3 /opt/codex-phone-relay/relay.py \
  --owner-file /var/lib/codex-phone-relay/owner.json --init-owner
sudo systemctl edit codex-phone-relay.service
```

在服务覆盖配置中填写实际地址，和手机、Ubuntu 连接器使用的 HTTPS 地址保持一致。

```ini
[Service]
Environment=CODEX_PHONE_ORIGIN=https://codex.example.com
```

中转监听 `127.0.0.1:8877`。用 `packaging/nginx.conf.example` 配合自己的域名和证书，或用 `packaging/Caddyfile.ip` 给公网 IP 配置证书。使用 IP 示例时，在 TLS 服务里另设 `CODEX_PHONE_PUBLIC_HOST` 为服务器公网地址，安装支持示例中 ACME 配置的 Caddy，并按 `packaging/codex-phone-tls.service` 检查程序路径和专用运行账户。公网只开放反向代理需要的端口。

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now codex-phone-relay.service
curl --fail http://127.0.0.1:8877/health
```

再用手机访问公网 HTTPS 地址，按新中转的 PIN 登录，重新配对各台电脑。新部署的默认附件暂存总量为 2 GB，单个文件上限为 300 MB。可在服务覆盖配置里用 `CODEX_PHONE_FILE_BUDGET` 调整附件暂存预算，字节为单位。

要在中转上启用 Web Push，请准备安装了 `pywebpush` 的 Python 虚拟环境，将 systemd 的 `ExecStart` 改为使用该虚拟环境的 Python，在原命令末尾加上 `--owner-push`，再重启中转。修改 `ExecStart` 时先写一行空的 `ExecStart=`，再写完整的新启动命令。手机主屏幕网页开启通知后即可接收审批和任务状态推送。

## 核对和构建

```sh
sha256sum -c SHA256SUMS
sh packaging/build-deb.sh
python3 -m unittest discover -s tests -v
```

项目中只保留可迁移的代码和安装文件。设备令牌、PIN、密钥环、聊天记录、中转数据库和附件临时副本由各自的系统单独管理。
