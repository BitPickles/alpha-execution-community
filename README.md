# Alpha Execution Community

Windows x64 本机量化工作台，版本 1.3.19。界面提供行情、账户、双腿策略、委托和成交记录。公开行情和双腿模拟可以在没有交易所凭据时使用。实盘通过随发行包提供的 Windows 执行服务运行。

## 安装

1. 在本仓库的 [Releases](https://github.com/BitPickles/alpha-execution-community/releases) 下载 Windows ZIP 和同版本的 SHA-256 校验文件。GitHub 自动生成的 Source code 压缩包用于查看源码。
2. 在 PowerShell 用 `Get-FileHash .\alpha-execution-community-1.3.19-win-x64.zip -Algorithm SHA256` 核对下载内容，全部解压，双击 **打开工作台.cmd**。
3. 默认地址是 `http://127.0.0.1:8913`。工作区保存在当前 Windows 用户的 `%LOCALAPPDATA%\AlphaExecutionCommunity`。

## 连接自己的账户

v1.3.19 自带的实盘连接器支持 Bitget 的 PREOPAIUSDT 和 Gate 的 OPENAI_USDT 两个现货市场。其他市场可在界面中显示行情或用于模拟，能否实盘以下单通道显示的结果为准。

在「设置」的账户管理中添加自己的交易所凭据，并运行身份、市场、费率和权限核验。Windows 使用当前用户的 DPAPI 保护本机密钥。

在「策略」创建双腿草稿，选择两腿账户和交易市场，填写每组数量或金额、价差阈值和预算。核对确认单里的方向和最大敞口后，再开始执行。具体可交易的组合由账户、市场和连接器的核验结果决定。双腿分别在交易所成交，第一腿成交后可能暂时留有敞口。

草稿、余额、挂单和成交记录都属于当前工作区。中断后再次打开同一工作区，先查看原交易组和订单状态，再处理未配平数量。

## 从源码构建

在 Windows x64 安装 Git 和 Python 3.12 x64，克隆本仓库，在仓库根目录运行以下命令。构建会下载按哈希锁定的运行时和依赖，运行隔离验收，通过后在指定目录输出 ZIP 和校验文件。

~~~powershell
py -3.12 -m scripts.build_community --output dist
~~~

验收使用合成账户、测试回报和本机通信。交易所实际成交取决于使用者配置的账户、权限、市场和当时行情。
