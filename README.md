# GDOU.NET 校园网自动登录

广东海洋大学 GDOU.NET 校园网（深澜 srun）的 Windows 自动认证 / 保活工具：纯 Python 标准库实现，Python 3.8+，**不需要 pip 安装任何依赖**。

用电脑时保持在线，掉线自动重连；连续 30 分钟没有键鼠操作就停止一切网络探测与登录，把校园网让给手机；回来操作电脑或睡眠醒来需要联网时，立即重新检测并认证。

- 协议：深澜 srun（`get_challenge` → `srun_portal`），与认证页 JS 等价的加密实现。
- 仅本机运行：只向学校认证服务器发认证请求；不修改系统 DNS、不装驱动、不设代理。
- 密码只保存在本机 `config.json` 或环境变量里，不写入日志、不通过网页接口回传；`config.json` 已在 `.gitignore` 中，**绝不入库**。

## 它怎么工作

### 1. 开机自启

`安装.bat`（或网页控制台里的「保存并激活」）会在当前用户的启动文件夹写入 `GDOU-AutoLogin.vbs`：

```
%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\GDOU-AutoLogin.vbs
```

登录 Windows 后，这个 VBS 会无窗口地用 `pythonw.exe` 启动守护进程：

```
pythonw.exe gdou_login.py --daemon --no-echo
```

- `--no-echo`：只写 `logs/gdou_login.log`，不往控制台打印。
- 默认方式不需要管理员权限；它随「登录 Windows」触发，不是开机未登录就运行。
- 想要计划任务（延迟 20 秒、可提权、每 5 分钟自检）见下面的「命令行方式」；网页控制台只安装启动文件夹方式。

### 2. 活跃时：定期检查，掉线自动重登

- 每隔 `check_interval` 秒（默认 60）确认一次是否**真的能上外网**。
- 外网检测并行请求多个地址（小米 / 谷歌 / 华为的 204、苹果 Success、微软 connecttest），不跟随跳转，任意一个返回正确的状态码和正文才算在线。被劫持到认证页、返回 200 的拦截页都不算在线；所有探测有总时限，不会一次卡几十秒。
- 判定掉线后自动走深澜 srun 登录：取 challenge → 计算加密参数 → 提交登录 → **再确认外网确实可通**才算成功。认证接口说成功、但外网仍不通（欠费、限速、没选套餐）也按失败处理。
- 服务器回执超时（如 `AUTH failed, BAS respond timeout.`）时不立刻判失败：先探测外网；若外网已通则记「服务器回执超时，但外网已经恢复，判定登录成功」并算成功，仍不通才按失败退避。
- 失败后按 `retry_interval × 连续失败次数` 退避：默认 15、30、45……秒，封顶 300 秒；检测或认证成功后连续失败计数清零，回到每 `check_interval` 秒一次。
- 日志会写「检测到未联网，尝试认证……」「登录成功，已联网 ✓」或「认证未成功，N 秒后重试（连续第 N 次）」。

### 3. 空闲时：停止一切网络探测与登录

- 通过 Windows `GetLastInputInfo` 读取键盘/鼠标空闲时间（非 Windows 或读不到时按「正在使用」处理，不会误暂停）。
- 连续 `idle_timeout` 秒（默认 1800 秒 = 30 分钟）没有操作 → 进入空闲模式：
  - **停止一切网络探测与登录**，不发起任何网络请求；
  - 只每隔 `idle_poll_interval` 秒（默认 5 秒）读一次空闲时间（本地 API，不访问网络）。
- 因此人离开 30 分钟后，校园网连接让给手机等其他设备，本程序不会把它抢回来。
- `idle_timeout` 设为 `0` 可关闭空闲暂停，始终按 `check_interval` 检测。

### 4. 重新操作、睡眠唤醒

- 空闲中一旦检测到键鼠操作（空闲时间小于 `idle_timeout`），立即恢复检测；若此时已断网，马上登录重连。
- 守护进程通过「两次调度的间隔」识别系统睡过一觉：
  - 睡前正在用电脑，或醒来后有人操作 → **立即补检**、必要时重连；
  - 醒来时用户已在操作 → 额外给约 120 秒的唤醒宽限，期间继续按 `check_interval` 检测；
  - 睡前在用电脑、但长睡后仍然没人操作（空闲已超过 `idle_timeout`）→ 只补检一次，随后回到空闲暂停，不会一直占着校园网；
  - 睡前本来就空闲、醒来也没人操作 → 继续暂停，不会因为睡了一觉就把校园网从手机上抢回来；等你回来操作时才恢复。
- 进程刚启动时有约 **180 秒启动宽限**：即使开机时键鼠仍空闲，也先完成检查和认证，然后才按空闲规则进入暂停。

### 5. 单实例锁与本地控制端口

- `gdou_login.lock` 是单实例锁（JSON：pid、控制端口、token、启动时间）。已有实例在运行时，再启动的实例会直接退出（日志「已有一个实例在运行，退出」），不会重复登录；残留的失效锁会被自动识别并接管。
- 守护进程只在 `127.0.0.1` 上监听一个**随机空闲端口**作为本地控制端口，并生成随机 token。网页控制台通过它让守护进程重载配置、立即检测；请求必须带正确的 `X-GDOU-Token`，Host 还必须是 `127.0.0.1` 或 `localhost`。
- 若控制端口启动失败，守护进程会退化到无控制端口模式继续工作（锁里 port 记为 0，按 pid 判断存活）。

## 快速开始：网页控制台（推荐）

不用手动编辑 JSON，也不用配置环境变量。

1. 先连上校园网 Wi-Fi，确认电脑已安装 Python 3.8+（安装时勾选 “Add python.exe to PATH”）。
2. 双击 **`打开控制台.bat`**。它会自动找 Python、启动本地网页控制台，并用默认浏览器打开形如 `http://127.0.0.1:<随机端口>/?t=<这次会话令牌>` 的地址。
   - 浏览器没自动打开：把窗口中打印的完整地址手动复制到浏览器。**`?t=…` 是这次控制台的随机令牌，不要发给别人。**
   - 固定端口：`打开控制台.bat --port 8765`；不想自动开浏览器：`打开控制台.bat --no-browser`。
3. 在表单里填 **学号** 和 **密码**；需要时展开「高级设置」：运营商后缀、portal、ac_id、Wi-Fi 名称、检查间隔、重试间隔、空闲暂停阈值（界面按分钟填，0 = 不暂停）、空闲轮询间隔。
4. 点击 **「保存并激活」**。它会按顺序做四件事，并把每一步结果显示出来：
   - **保存配置**：把表单写入 `config.json`（密码留空 = 保留已保存的密码；密码不会回显）；
   - **开机自启**：勾选「同时启用 Windows 开机自启」（默认勾选）且启动文件夹还没有 `GDOU-AutoLogin.vbs` 时，调用 `install.ps1` 安装；已安装时自动跳过；
   - **守护进程**：没在运行就用 `--daemon --no-echo` 在后台拉起；已在运行则让它重载配置并等待确认（最多约 60 秒）；
   - **立即检测**：让守护进程马上检测/认证一次（刚启动或刚重载配置时它本来就会立即检测；其余情况会发送「立即检测」指令）。
5. 之后看「当前状态」确认在线。若提示欠费、需要选运营商套餐等，点页面上的「打开认证页」在浏览器里手动处理一次。

### 控制台页面能做什么

| 区域 | 内容 |
| --- | --- |
| 当前状态 | 守护进程运行中 / 未运行；在线 / 正在检测 / 正在启动 / 空闲暂停 / 离线；最近一次说明与上次检测结果；上次检查与下次检查；空闲时长；当前账号与 Wi-Fi；空闲暂停策略 |
| 账号表单 | 学号、密码（可显示/隐藏，已保存时留空不改）、高级设置；勾选「同时启用 Windows 开机自启」；「保存并激活」；显示保存、自启、守护进程、立即检测各步骤结果，并等待、显示第一次检测的结果 |
| 环境自检 | `config.json` 是否存在、是否有效；哪些环境变量已设置、哪些必需变量未设置；账号密码来自环境变量还是 config.json；谁覆盖了谁；具体报错 |
| 运行日志 | `logs/gdou_login.log` 最后约 80 行，等宽字体滚动显示；页面每 2 秒自动刷新（标签页隐藏时暂停轮询） |
| 快捷操作 | 立即检测、打开认证页、刷新、卸载开机自启（已安装自启时可用）、关闭控制台 |
| 本机与自启 / 诊断信息 | 开机自启状态与启动脚本路径、`config.json` 路径、日志路径、Python 版本与解释器路径、工作目录 |

### 关闭页面 / 窗口之后，守护进程还在吗？

- **在。** 关闭浏览器标签页只会断开页面（网页服务仍在，直到点「关闭控制台」或关窗口）；点「关闭控制台」或关掉控制台窗口只会结束网页控制台进程。后台守护进程（网页控制台以脱离方式启动，或由开机自启的 VBS 启动）会继续运行。
- 「卸载开机自启」只删除开机自启项（启动文件夹的 VBS，以及存在的 `GDOU-AutoLogin` 计划任务），不会结束正在运行的守护进程。
- 页面没有「停止守护进程」按钮。要立刻停掉它：打开任务管理器 → 「详细信息」→ 找到运行 `gdou_login.py` 的 `pythonw.exe` / `python.exe` → 结束任务（自启的是 `pythonw.exe`；由网页控制台拉起的可能是 `python.exe`，无窗口）。
- 如果守护进程是你在命令行前台运行 `python gdou_login.py --daemon` 启动的，按 `Ctrl+C` 即可停止（会写日志并清理锁文件）。
- 只想改账号、不用停守护进程：在控制台再点一次「保存并激活」，它会重载配置并立即检测。
- 强制结束进程后残留的 `gdou_login.lock` 不用手动删，下次启动会自动识别为失效锁并接管。

## 命令行方式

想手动管配置、或者不依赖网页控制台：

1. 在项目目录的 cmd 里复制配置模板，然后把 `username`、`password` 改成自己的（只能是 ASCII 字符）：
   ```bat
   copy config.example.json config.json
   ```
   `portal`、`ac_id` 等一般保留默认即可。
2. 双击 **`安装.bat`**（等价于 `powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1`）。它自动找 Python 3.8+、对 `gdou_login.py` 做语法检查，再在启动文件夹写入 `GDOU-AutoLogin.vbs`。不需要管理员。
3. 双击 **`立即登录.bat`**（= `python gdou_login.py --once --wifi`），看到「登录成功，已联网 ✓」就说明账号密码和网络都对了；再跑 `诊断.bat` 或 `python gdou_login.py --status`，重启一次验证自启。

### install.ps1 选项

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1                   # 默认：启动文件夹 VBS（无需管理员）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Task            # 计划任务（需管理员）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Task -Resilient # 计划任务每 5 分钟自检
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Task -Highest   # 计划任务最高权限运行
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall       # 卸载
```

| 参数 | 行为 |
| --- | --- |
| 不带参数 | 把 `GDOU-AutoLogin.vbs` 写进当前用户启动文件夹。登录 Windows 后以 `pythonw.exe` 无窗口运行 `gdou_login.py --daemon --no-echo`。不需要管理员 |
| `-Task` | 注册名为 `GDOU-AutoLogin` 的计划任务：登录 Windows 时触发，**延迟 20 秒**；动作仍是 `pythonw.exe "…\gdou_login.py" --daemon --no-echo`；同时删除启动文件夹里的 VBS（二选一，避免重复）。注册/删除计划任务需要管理员 |
| `-Resilient` | 与 `-Task` 同用：任务增加**每 5 分钟重复**的触发（单实例锁保证重复触发不会多开），并设置了错过计划后尽快启动、失败后重启，覆盖睡眠唤醒、进程被杀等情况 |
| `-Highest` | 与 `-Task` 同用：计划任务以**最高权限**运行。想让它自动执行 `netsh wlan connect` 连 Wi-Fi 时需要 |
| `-Uninstall` | 删除启动文件夹的 `GDOU-AutoLogin.vbs`，并注销 `GDOU-AutoLogin` 计划任务；**不会结束正在运行的守护进程**。注销计划任务需要管理员 |

`安装.bat -Task` 会把参数原样转发给 `install.ps1`；`卸载.bat` 等于 `install.ps1 -Uninstall`。

注意：网页控制台的「开机自启」状态只检查启动文件夹里的 `GDOU-AutoLogin.vbs`，不检查计划任务。用 `-Task` 安装后，控制台会显示未安装，再点「保存并激活」可能补装一份 VBS；两者由单实例锁保证不会同时登录。计划任务请用 `install.ps1 -Uninstall` 或任务计划程序管理。

### 指定 Python 解释器：GDOU_PYTHON

`_find_python.bat` 和 `install.ps1` 都优先使用 `GDOU_PYTHON` 指向的 `python.exe`；不设置时自动在 PATH、`py` 启动器、注册表和常见目录里找 Python 3.8+（`install.ps1` 还要求同目录有 `pythonw.exe`）。

```bat
set GDOU_PYTHON=D:\Python\Python310\python.exe
安装.bat
```

`set` 只对当前窗口有效；要长期生效用 `setx GDOU_PYTHON "D:\Python\Python310\python.exe"`。`GDOU_PYTHON` 不是 `gdou_login.py` 的配置项，只影响安装脚本/批处理选用哪个解释器。

网页控制台安装开机自启时，会把当前控制台正在用的解释器通过 `GDOU_PYTHON` 传给 `install.ps1`，让自启项与控制台使用同一个 Python。

## 环境变量（GDOU_*）

| 变量 | 对应字段 | 必需 | 说明 |
| --- | --- | --- | --- |
| `GDOU_USERNAME` | `username` | 是 | 学号 / 工号 |
| `GDOU_PASSWORD` | `password` | 是 | 上网密码 |
| `GDOU_DOMAIN` | `domain` | 否 | 运营商后缀，如 `telecom` / `cmcc` / `unicom`（可空） |
| `GDOU_PORTAL` | `portal` | 否 | 认证服务器地址，如 `10.129.1.1`（可空，留空自动探测） |
| `GDOU_AC_ID` | `ac_id` | 否 | 认证参数 ac_id（默认 `17`） |
| `GDOU_WIFI_SSID` | `wifi_ssid` | 否 | 校园 Wi-Fi 名称（默认 `GDOU.NET`） |
| `GDOU_CHECK_INTERVAL` | `check_interval` | 否 | 在线时检查间隔秒数（默认 `60`） |
| `GDOU_RETRY_INTERVAL` | `retry_interval` | 否 | 认证失败后的重试间隔基数秒数（默认 `15`） |
| `GDOU_IDLE_TIMEOUT` | `idle_timeout` | 否 | 无操作多少秒后暂停检测，`0` = 不暂停（默认 `1800`） |
| `GDOU_IDLE_POLL_INTERVAL` | `idle_poll_interval` | 否 | 空闲时读一次键鼠活动的间隔秒数（默认 `5`） |
| `GDOU_PYTHON` | —（不是配置项） | 否 | 给 `_find_python.bat` / `install.ps1` 指定 `python.exe` |

- **优先级：环境变量 > `config.json` > 内置默认值。** 同名环境变量只要设置了（非空）就覆盖 `config.json` 的值；覆盖情况会显示在网页的「环境自检」里。
- **不设环境变量、只用 `config.json` 或网页表单完全可以。** 「必需」说的是账号密码这两个凭据要有来源，不是「必须设置环境变量」。
- 环境变量为空串视为未设置（其它字段会去掉首尾空白）。整数字段的环境变量不合法时，自检会报错并指出变量名（例如 `环境变量 GDOU_CHECK_INTERVAL：check_interval 需在 1 到 86400 之间`）。
- 两类来源都没有账号密码时，报错会**点名**缺的是它们：网页接口/页面提示“缺少必填项…或设置环境变量 GDOU_USERNAME、GDOU_PASSWORD 后重试。当前未设置的必需环境变量：GDOU_USERNAME、GDOU_PASSWORD。”；`--probe` 打印 `未设置的必需环境变量：GDOU_USERNAME、GDOU_PASSWORD` 和 `配置里缺少字段：username、password`；`--once` 等命令打印 `配置无效：缺少必填项：username、password。…` 并以退出码 2 结束。
- **用 `config.json` 时，看到 `GDOU_USERNAME` / `GDOU_PASSWORD`「未设置」不用管。** 环境自检的 `missing_env` 只是如实列出没设置的必需环境变量（即使 config.json 已填好、配置有效也会列出）；判断能否运行看「配置有效 / `valid: true`」和「缺少字段为空」。
- 网页保存配置时不会把环境变量值写进 `config.json`。环境变量想长期生效，用系统「环境变量」设置或 `setx`。

## config.json 字段

`config.json` 与程序同目录，UTF-8 JSON。`config.example.json` 是带默认值的模板。

| 字段 | 默认值 | 说明 / 范围 |
| --- | --- | --- |
| `username` | `""` | 必填，学号 / 工号；只能用 ASCII |
| `password` | `""` | 必填，上网密码；明文保存在本机；只能用 ASCII |
| `domain` | `""` | 运营商后缀：`telecom` 电信、`cmcc` 移动、`unicom` 联通；留空 = 校园网内网。登录时自动拼成 `学号@domain` |
| `portal` | `"10.129.1.1"` | 认证服务器地址（可带端口）。一般保持默认；探测不通会自动改用自动探测 |
| `ac_id` | `"17"` | 认证点参数，默认 17。登录时依次尝试：`ac_id` → 认证页里探测到的 ac_id → `ac_id_candidates` |
| `ac_id_candidates` | `["17", "1"]` | ac_id 候选列表，按序回退 |
| `portal_candidates` | `["10.129.1.1", "10.0.0.55", "10.0.1.1"]` | 自动探测失败时依次尝试的认证服务器（会先试默认网关和认证页线索） |
| `wifi_ssid` | `"GDOU.NET"` | 要自动连接的 Wi-Fi 名称；留空 = 不尝试。需系统里已保存该 Wi-Fi；`netsh` 连接常需管理员 |
| `check_interval` | `60` | 1–86400（秒）：在线时的检查间隔 |
| `retry_interval` | `15` | 1–3600（秒）：失败退避基数，连续第 n 次失败后等 `min(retry_interval × n, 300)` 秒 |
| `idle_timeout` | `1800` | 0–86400（秒）：连续无键鼠操作多久进入空闲暂停；`0` = 关闭空闲暂停 |
| `idle_poll_interval` | `5` | 1–60（秒）：空闲时读一次键鼠空闲时间的间隔（不访问网络） |
| `n` | `"200"` | srun 认证请求参数，保持默认，不要随意改 |
| `type` | `"1"` | srun 认证请求参数，保持默认，不要随意改 |
| `os` | `"windows+10"` | srun 认证请求参数，保持默认，不要随意改 |
| `name` | `"windows"` | srun 认证请求参数，保持默认，不要随意改 |

- **`config.json` 已被 `.gitignore` 忽略，绝不入库。** `logs/`、`gdou_login.lock` 同样不入库。
- 整数字段也接受数字字符串；`ac_id_candidates` / `portal_candidates` 也接受逗号分隔的文本；保存时会归一化成标准类型。未知键会被忽略（网页保存时保留原样）。
- 账号或密码含中文等非 ASCII 字符会在校验时报错（深澜的协议加密只支持 ASCII）。
- 修改 `config.json` 后，正在运行的守护进程不会自动感知：去控制台再点一次「保存并激活」让守护进程重载，或者结束守护进程后重新激活。网页表单保存时，`password` 留空表示保留旧密码。
- `portal` / `ac_id` 一般保持默认即可：若配置的 portal 无响应，会按「上次成功的服务器 → 认证页劫持线索 → 默认网关 → `portal_candidates`」继续查找；ac_id 失败也会用候选值回退。

## 命令行参数

```bat
python gdou_login.py --daemon            :: 守护模式（也是不带动作参数时的默认行为）
python gdou_login.py --once              :: 检测一次，未联网就登录一次
python gdou_login.py --once --force      :: 跳过“已联网”预检，强制走一次认证接口
python gdou_login.py --once --wifi       :: 先尝试连 Wi-Fi 再登录
python gdou_login.py --probe             :: 诊断
python gdou_login.py --status            :: 是否已联网 + 守护进程状态
python gdou_login.py --open-portal       :: 找认证页并用浏览器打开
python gdou_login.py --logout            :: 注销当前 IP（调试用）
```

| 参数 | 作用 |
| --- | --- |
| `--daemon` | 守护模式。不带任何动作参数时默认也是它；开机自启与网页控制台拉起的都是 `--daemon --no-echo` |
| `--once` | 检测一次：已在线直接结束；未在线就登录一次。可与 `--force`、`--wifi` 组合 |
| `--force` | 配合 `--once`：跳过「已联网」预检，强制走一次认证接口（用来验证账号密码）。已在线时可能被服务器回 `ip_already_online` 而失败，属正常。只给 `--force` 不起作用 |
| `--probe` | 诊断：打印配置是否有效、缺哪些必需环境变量/字段、当前 Wi-Fi、默认网关、能否直连外网、认证页线索、各候选 portal 的探测结果。不改配置；返回 0 |
| `--status` | 打印「已联网（无需认证）/未联网（需要认证）」和守护进程状态（pid、活跃/空闲暂停、最后消息）。在线返回 0，未联网返回 1。不登录 |
| `--wifi` | 配合 `--once`：先尝试 `netsh wlan connect` 配置里的 Wi-Fi（系统需已保存该 SSID；常需管理员）。守护进程启动时本来就会按 `wifi_ssid` 试一次 |
| `--logout` | 注销当前 IP（调试用，会让本机掉线）：成功 0，失败 1 |
| `--open-portal` | 探测认证页并用默认浏览器打开；找不到时退回配置的 portal、默认网关。已找到并打开 0，否则 1 |
| `--no-echo` | 不往控制台打印日志，只写 `logs/gdou_login.log`（后台启动用） |

**退出码**：`0` 成功（`--once` 已在线或登录成功；`--status` 在线；`--logout` / `--open-portal` 成功；守护进程正常退出，或已有实例在运行而退出）；`1` 失败（`--once` 登录失败、`--status` 未联网、`--logout` / `--open-portal` 失败）；`2` 配置无效（`--once`、`--logout`、守护模式加载配置失败时）。

**注意**：`--force` 只在 `--once` 中生效，`--once --force` 才是强制认证。多个动作参数同时出现时只执行一个，判断顺序是 `--status` → `--open-portal` → `--probe` → `--logout` → `--once` → 守护模式。

## 文件与目录

| 文件 / 目录 | 作用 |
| --- | --- |
| `gdou_login.py` | 主程序：srun 协议、外网/认证页探测、登录/注销、配置与环境变量、空闲调度、守护进程、单实例锁、本地控制端口、命令行入口 |
| `gdou_webui.py` | 本地网页控制台后端：只监听 127.0.0.1，随机 token，`/api/*` 接口，负责调用 `install.ps1`、拉起/控制守护进程。可单独运行：`python gdou_webui.py [--port N] [--no-browser]` |
| `webui.html` | 控制台页面（与 `gdou_webui.py` 必须同目录；CSS/JS 内联，完全离线可用） |
| `打开控制台.bat` | 找 Python 并启动 `gdou_webui.py`（默认自动选空闲端口并打开浏览器）；参数会转发，如 `打开控制台.bat --port 8765` |
| `安装.bat` | 运行 `install.ps1` 安装开机自启；参数原样转发（如 `安装.bat -Task -Highest`） |
| `立即登录.bat` | 运行 `gdou_login.py --once --wifi`，立刻登录一次；窗口里能看到结果与退出码 |
| `诊断.bat` | 运行 `gdou_login.py --probe`，出问题先跑它 |
| `打开认证页.bat` | 运行 `gdou_login.py --open-portal`，用浏览器打开校园网认证页 |
| `卸载.bat` | 运行 `install.ps1 -Uninstall`，卸载开机自启（不结束正在运行的守护进程） |
| `install.ps1` | 安装/卸载开机自启：启动文件夹 VBS 或计划任务；自动找 Python（支持 `GDOU_PYTHON`） |
| `_find_python.bat` | 给其它 bat 找 Python 3.8+（`GDOU_PYTHON` → PATH 的 python → `py -3`），结果放在 `PY` 变量里 |
| `config.example.json` | 配置模板，含全部字段与默认值 |
| `config.json` | 你的真实配置（学号、密码等），自己复制或由网页生成；**不入库** |
| `tests/` | 自动化测试与手动排查脚本，见[测试](#测试) |
| `logs/gdou_login.log` | 运行日志（自动创建；超过 2 MB 会轮转为 `gdou_login.log.1`） |
| `gdou_login.lock` | 守护进程单实例锁（JSON：pid / port / token / started）；自动生成、自动清理；残留会被识别为失效锁 |

## 日志与排错

出问题按这个顺序看：

1. 跑 **`诊断.bat`**（或 `python gdou_login.py --probe`）：看「当前 Wi-Fi」「默认网关」「能直连外网」「认证页线索」、各候选地址是不是深澜认证接口。
2. 看 **`logs/gdou_login.log`**（每行 `年-月-日 时:分:秒 [级别] 消息`；`--no-echo` 时只写文件）：
   ```powershell
   Get-Content .\logs\gdou_login.log -Tail 40 -Encoding UTF8
   ```
3. `python gdou_login.py --status` 看当前是否在线、守护进程是否在跑、处于活跃还是空闲暂停。
4. 网页控制台里看「当前状态」「环境自检」「运行日志」。失败时的 `last_message` 与日志最后几行通常已经写明原因。

| 现象 | 原因 / 处理 |
| --- | --- |
| 日志 `登录被拒绝…ldap_bind` | 账号或密码不对（上网密码可能和教务系统不同）。先用「打开认证页」在浏览器确认密码，再到控制台修改并「保存并激活」 |
| `ip_already_online` /「服务器表示该 IP 已经在线…」 | 同一账号的其它设备在线占着会话；本轮不重复抢登，稍后按退避再试。想在电脑上用，先在手机/其它设备注销该账号的会话 |
|「没能找到校园网认证服务器」/ 诊断里全部「不是/无响应」 | 没连上校园网（可能是手机热点/别的 Wi-Fi），或认证页改版。看「当前 Wi-Fi」和 `wifi_ssid`；仍不行用「打开认证页」或 `打开认证页.bat` 手动登一次，并把浏览器的认证服务器地址填进 `portal` |
|「注意：当前连的不是「GDOU.NET」…」 | 当前 Wi-Fi 不是配置的 `wifi_ssid`；连对的 Wi-Fi，或把 `wifi_ssid` 改成实际 SSID |
| 提示 `ac_id` 相关错误 | 不同区域/楼栋的 ac_id 可能不同：打开认证页看 URL 中的 `ac_id=` 填进 `ac_id`；程序也会按 `ac_id_candidates` 回退 |
| 账号密码没错但被拒，或被提示要选运营商 | `domain` 填 `telecom`（电信）/ `cmcc`（移动）/ `unicom`（联通），登录账号会变成 `学号@domain`。还不行先在认证页手动登录并选好套餐 |
|「认证接口返回成功，但仍无法访问外网」 | 欠费、限速、没选套餐或未真正上线。先在浏览器认证页完成登录/缴费；本程序不会把这种情况当成功 |
| 日志「认证服务器回执超时…」 | 网关已接受登录但回执慢或丢失。程序会先探测外网：已通则判定登录成功；仍不通才按失败退避，稍后再试，通常不需要改配置 |
| 自检说没设置 `GDOU_USERNAME` / `GDOU_PASSWORD`，但 `config.json` 已填好、配置有效 | 正常。`missing_env` 只是列出没设置的环境变量；以配置有效为准，可以忽略（见「环境变量」） |
| `配置无效：缺少必填项：username、password` | 环境变量和 `config.json` 都没有账号密码。用控制台填写并「保存并激活」，或设置环境变量（网页报错会点名 `GDOU_USERNAME`、`GDOU_PASSWORD`） |
| 改完 `config.json` 不生效 | 守护进程不会自动重读文件：在控制台再点「保存并激活」让守护进程重载，或结束它后重新激活 |
|「启动本地控制台失败…端口…」/ 控制台窗口说端口被占用 | 默认 `--port 0` 会自动选空闲端口；手动 `--port N` 被占用时换一个（`打开控制台.bat --port 8765`）或去掉 `--port` |
| 页面提示找不到 `webui.html` | 页面文件缺失或不在 `gdou_webui.py` 同目录；重新完整获取项目文件 |
| 安装自启失败、计划任务注册失败 | 默认写启动文件夹不需要管理员；`-Task`、`-Highest`、注销计划任务需要**管理员** PowerShell。启动文件夹被管控时改用 `-Task`，或先手动 `python gdou_login.py --once` 验证认证本身 |
| 日志「自动连 Wi-Fi 需要管理员权限」 | `netsh wlan connect` 需权限；让 Windows 自己连（手动连一次并勾选自动连接），或用 `install.ps1 -Task -Highest` |
| 网页或 `--status` 显示守护进程未运行 | 先点「保存并激活」；仍不行看运行日志（配置无效等都会写到日志或步骤结果里） |
| 日志 `未捕获异常` / `启动失败`（FATAL） | 看堆栈前后文与自检里的 `配置问题`；把 `--probe` 输出和日志一起排查 |

## 卸载

1. 卸载开机自启：在控制台「快捷操作」里点「卸载开机自启」，或双击 `卸载.bat`（= `install.ps1 -Uninstall`，会删 VBS 与计划任务）。
2. 结束正在运行的守护进程（任务管理器 → 结束运行 `gdou_login.py` 的 `pythonw.exe` / `python.exe`），并关掉控制台窗口。
3. 删除整个项目文件夹（连同 `config.json`、`logs/`、锁文件）。如果之前设过 `GDOU_*` 环境变量，记得在系统环境变量里清掉。

## 测试

```bat
python -m unittest discover -s tests -v
```

- 约 200 个用例（当前 200 个），全部离线（约 20 秒）：不访问真实校园网、不读取真实 `config.json`、不改系统自启。
- 覆盖：`test_config.py`（配置读取/校验/保存、环境变量优先级、不回显密码）、`test_scheduler.py` 与 `test_daemon.py`（空闲暂停、启动宽限、退避封顶、睡眠唤醒、单实例锁/控制端口、CLI 退出码）、`test_webui.py`（本地 HTTP 服务、token/Host 校验、激活流程、卸载自启、关闭控制台）。
- 两个独立脚本不属于 unittest 套件，需要单独运行：
  ```bat
  python tests\test_crypto.py   :: 与 reference_crypto.py 逐位比对 base64、xencode、info、hmac、chksum
  python tests\test_e2e.py      :: 用本地 mock_srun_server.py 假深澜服务器联调完整登录、ac_id 回退、运营商后缀、劫持探测
  ```
- `tests/` 里另有几个手动排查脚本（`campus_probe.py`、`portal_probe.py`、`find_portal_url.py`、`fetch_portal_js.py`、`inspect_portal_js.py`、`logout_relogin_test.py`），它们会访问真实网络或读取本机浏览器历史副本，不属于自动测试，按需手动使用。

## 安全与隐私

- **网页只在本机**：`gdou_webui.py` 只监听 `127.0.0.1`，不监听局域网；每次启动生成随机 token 放在打开地址的 `?t=` 参数里，页面读取后保存在内存；所有 `/api/*` 请求都要带正确的 `X-GDOU-Token` 且 Host 只能是 `127.0.0.1` / `localhost`，仅允许 GET/POST，所有响应都带 `no-store` 与 CSP 等安全头。不要把带 `?t=` 的地址发给别人。
- 守护进程的本地控制端口同样只绑定 `127.0.0.1`，随机端口 + 随机 token（写在 `gdou_login.lock` 里）。
- **密码是明文**：保存在本机 `config.json` 里（或你设置的环境变量里）。它不会被写进日志，也不会被网页接口返回（网页只显示是否已保存）。`config.json`、`logs/`、`gdou_login.lock` 都在 `.gitignore` 里，**绝不入库**。
- **别把含 `config.json` 的目录分享、上传网盘或打包发给别人**；要分享只发不含 `config.json`、`logs/`、`gdou_login.lock` 的副本。截图日志/控制台前也留意学号、Wi-Fi 名等个人信息。
- 程序不修改系统 DNS、不装驱动、不设代理、不劫持流量；只读取 `route print` / `netsh wlan show`，在 `wifi_ssid` 非空时尝试 `netsh wlan connect`（可选），并按需写入开机自启项。
- 登录请求里的密码不是明文：按深澜 srun 的算法生成 HMAC-MD5、SHA1、xEncode 等参数（与门户 JS 等价）。如果学校更换认证系统（不再是深澜 srun），本工具需要相应调整。
