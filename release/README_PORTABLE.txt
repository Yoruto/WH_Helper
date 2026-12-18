WH_Helper 便携版 ({tag})
========================================
构建提交: {commit}
构建时间: {built_at}
参考 OnlineTrader 基线 SHA: {ot_ref}

一、目录结构
- WH_Helper.exe                  主程序（桌面策略工作台，同时内置 --ctp-worker 只读行情子模式）
- _internal/                     Qt、Win32/COM、CTP 行情原生库与 WH6 控件映射资源
- config/
    runtime.json                 运行环境与终端配置（CTP 前置、恢复参数、状态与配置路径）
    trade.json                   DSV 全局策略参数
    symbols.json                 默认日盘监控合约清单
    symbols_night.json           夜盘监控合约清单预设
    wh6_credentials.example.json 文华6模拟账号凭证模板（请勿将真实密码填入此模板）
- .local/                        首次运行自动创建：本机凭证、策略状态与运行日志

二、首次使用步骤（仅限文华6模拟版，严禁接入实盘账户）
1. 将整包解压至任意本地目录（支持含中文/空格路径，所有相对路径均锚定到本程序目录）。
2. 复制 config\wh6_credentials.example.json 为 .local\wh6_credentials.json，填写你的文华6模拟账号与密码；
   若需使用「一键启动终端」，在 .local\wh6_credentials.json 或 config\runtime.json 的 bridges.wh6.exe_path
   中填入本机 mytrader_wh.exe 完整路径（也可先手动启动并登录文华6模拟版，按 Ctrl+~ 打开账户大窗口）。
3. 双击 WH_Helper.exe 启动工作台（默认不会自动开启策略交易）。
4. 在工作台核对账户就绪状态（CONNECTED）与策略参数/合约后，再手动点击「启动策略」。

三、常用命令行模式
- 默认启动工作台：
    WH_Helper.exe
- 切换夜盘合约清单启动：
    WH_Helper.exe --symbols config\symbols_night.json
- 离线 Mock 诊断模式（不连接文华6）：
    WH_Helper.exe --bridge mock
- 运行环境与资源自检（因 GUI 子系统无独立控制台，可配合 --output 写文件或在 PowerShell 管道查看）：
    WH_Helper.exe --verify-runtime --output verify_runtime.json
    .\WH_Helper.exe --verify-runtime | Out-String
- 离线加载冒烟自检：
    WH_Helper.exe --smoke-test --output smoke_test.json

四、注意事项
- 本程序只支持文华财经 6（WH6）模拟版，强制校验“模拟”身份与已绑定模拟账号。
- 若遇到 Bridge 超时隔离或未知单暂停，请先在 WH6 模拟端人工核对实际持仓与委托，再于工作台顶部告警条点击解除暂停。
- 请勿将 .local\ 目录下的个人凭证、状态文件或日志随包分发给他人。
