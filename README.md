# 森亚露露卡 · Antigravity 模型额度桌面宠物

以《名侦探光之美少女！》中的 **森亚露露卡（Cure Arcana Shadow / 奥秘·暗影天使）** 为主题打造的 Windows PyQt6 透明桌面宠物，常态化悬浮显示 **Google Antigravity** 各大 AI 模型组的剩余额度与重置倒计时，支持脱离 Antigravity 独立运行、离线缓存降级与自定义日语原声字幕联动。

## 核心功能

- **极简常态化模型额度看板**：
  - 按模型大类分组显示（`Gemini 模型`、`Claude 和 GPT 模型`、`Gemini 4 Argon` 等），直观展示**周限额 / 5 小时限额**紫金能量条与实时重置倒计时。
  - 顶部支持**一键切换 2D 形态（`👗`）**、一键刷新（`↻`）、全组/单组切换（`▴/▾`）、**一键收起整个额度面板（`—`）**与精简设置入口（`⚙`）。
- **单请求极速同步与智能省流**：
  - 持久化缓存账号 `project_id` 与套餐等级并复用全局 HTTP Keep-Alive 连接池，日常同步仅发 **1 次**核心配额请求（省去重复元数据与冗余 `userinfo` 查询）。
  - 支持事件驱动“对话结束即刷”、重置倒计时归零自动刷新、隐藏/收起自动停刷、闲时自适应降频，以及 Diff 增量更新（额度未变时不重建控件与菜单）。
- **离线缓存与优雅降级**：
  - 每次联网同步成功后自动将真实额度缓存至 `~/.ruruka_pet/quota_cache.json`。
  - 断网或未开代理时保留上次真实额度与本地倒计时递减，状态栏保持单行简洁中文提示并自动指数退避，联网后无感恢复。
- **三形态 2D 透明立绘与高帧率低占用渲染**：
  - 内置三套同画风 2D 萌系透明立绘，支持在看板刷新键旁（`👗`）、设置弹窗或右键/托盘菜单一键换装（每套均含待机、吃冰淇淋、推理思考、低额度警戒 4 种表情）：
    - **暗影天使（黑紫）**：Cure Arcana Shadow，配套暗影紫金魔法阵与星芒粒子；
    - **奥秘天使（纯白）**：Cure Arcana 净化纯白百合形态，自动切换圣洁白金/柔粉光晕与魔法阵；
    - **日常常服**：变身前灰金双呆毛 + 黑色哥特侦探斗篷常服。
  - 启用高清缩放缓存与离屏贴图预渲染（光晕、阴影、60° 对称旋转魔法阵与粒子），支持 **30 / 60 / 90 FPS**（默认 **60 FPS**）极低 CPU 占用运行，隐藏到托盘自动停帧。
- **独立启动、闲置桌面漫步与防打扰体验**：
  - 支持 **Windows 开机自动启动**（`HKCU\...\Run`，无需管理员权限）与 **桌面/开始菜单快捷方式一键创建**（原生 Unicode COM `IShellLinkW`，兼容日语 CP932 等任意系统区域设置）。
  - **闲置 3 分钟自由漫步（默认开启）**：3 分钟未操作键鼠时露露卡会在桌面工作区内欢快小跑、自动转向与短暂驻足；通过 Windows `SHQueryUserNotificationState` + 前台窗口全屏几何双保险检测，**全屏看视频、独占/无边框全屏打游戏、锁屏或锁定位置时自动禁止漫步**，动一下鼠标立即刹停。
  - Windows 命名互斥锁防止重复启动，支持右键/设置一键**锁定位置（防误拖）**与开关闲置漫步。
- **点击触发自定义日语原声 + 字幕一一对应**：
  - 仅在用户主动左键单击/双击投喂时发声，无打扰人的定时自动播报。
  - 支持将本地 `.mp3` / `.wav` 语音切片放入 `~/.ruruka_pet/voices/<event>/` 并在 `manifest.json` 中配置对应中/日字幕与表情，点击时语音与头顶气泡台词精准同步。
- **可选 Antigravity UDP 动作联动**：
  - 默认监听 `127.0.0.1:18999`，可接收 `{"event": "thinking" | "coding" | "celebrate" | "idle"}` 驱动思考与庆祝动画。

## 快速开始

### 1. 环境要求与安装

- Windows 10 / 11
- Python 3.11+（已在 Python 3.14 + PyQt6 6.12 验证）

```powershell
pip install -r requirements.txt
```

### 2. 启动方式

- **无黑框启动**：双击 `start_pet.vbs` 或运行 `pythonw launch_pet.py`
- **命令行启动**：双击 `start_pet.bat` 或运行 `python -m ruruka_pet`
- **独立常驻**：打开面板 `⚙ 设置`，可勾选「开机自动启动」并点击「📌 桌面快捷方式」生成带专属图标的快捷方式。

### 3. 连接 Antigravity 账号

1. **配置 OAuth 客户端（开源版不含内置 Client Secret）**：
   - 方式 A：设置环境变量 `ANTIGRAVITY_OAUTH_CLIENT_ID` 和 `ANTIGRAVITY_OAUTH_CLIENT_SECRET`
   - 方式 B：创建 `~/.ruruka_pet/oauth_client.json`：
     ```json
     {
       "client_id": "<your-oauth-client-id>",
       "client_secret": "<your-oauth-client-secret>"
     }
     ```
2. 点击桌宠面板齿轮 `⚙`：
   - 选择 **「从本机导入」**（读取本机已登录的 Antigravity IDE 或 `agy` CLI 凭据），或
   - 选择 **「浏览器登录」** 完成 Google OAuth 2.0 PKCE 授权。
3. 未配置或未登录时会自动进入演示模式，可先完整体验交互界面。

### 4. 自定义日语原声包（可选）

出于版权合规考虑，本仓库**不包含**任何动画原声音频文件。你可以将自行截取的音频（`.mp3` / `.wav` / `.ogg` / `.m4a` / `.flac`）放入 `~/.ruruka_pet/voices/` 对应子目录（`click/`、`icecream/`、`alert/` 等），并在 `~/.ruruka_pet/voices/manifest.json` 中配置对应的中/日字幕与表情：

```json
{
  "watashi_no_kotae": {
    "ja": "私の答え、示します！",
    "cn": "我的答案，现在展示给你看！",
    "mood": "thinking"
  }
}
```

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## 目录结构

```text
ruruka-antigravity-pet/
├── launch_pet.py             # 无工作目录依赖的独立入口
├── start_pet.vbs             # Windows 无黑框启动脚本
├── start_pet.bat             # Windows 命令行启动脚本
├── requirements.txt
├── assets/
│   ├── ruruka.ico            # 专属应用图标
│   ├── raw/                  # 暗影形态 2D 原始立绘素材
│   ├── generated/            # 奥秘天使（纯白）与常服形态 2D 原始素材
│   └── sprites/              # 自动抠图后的三形态透明 PNG 精灵图
├── ruruka_pet/
│   ├── __main__.py           # 单实例互斥锁与程序入口
│   ├── ui_pet.py             # 透明桌宠画布、额度看板与极简设置弹窗
│   ├── quota_api.py          # Antigravity 额度查询、离线缓存与异常归类
│   ├── autostart.py          # 开机自启与原生 Unicode 快捷方式生成
│   ├── roaming.py            # 系统闲置检测与全屏视频/游戏防打扰判定
│   ├── voice.py              # 本地原声切片、manifest 字幕映射与播放引擎
│   ├── character.py          # 角色人设与默认中/日台词库
│   ├── sprite_processor.py   # 绿幕抠图与精灵图预处理
│   └── config.py             # 配置持久化
└── tests/
    └── test_pet.py           # 单元测试与 UI 冒烟测试
```

## 参考项目致谢

本项目在配额接口与桌宠架构设计上参考了以下开源社区项目：

- `wusimpl/AntigravityQuotaWatcher` — Google Cloud Code API OAuth 配额查询与本地凭证解析思路
- `nokryong/CodePet` — AI Agent 桌面宠物与额度监控架构
- `wangshuaifbj-collab/awesome-antigravity-pet` — Windows PyQt6 透明桌面伴侣与生命周期 Hook 联动思路
- `Draculabo/AntigravityManager` / `jlcodes99/vscode-antigravity-cockpit` — Antigravity 多模型配额池与看板设计参考

## 声明与开源协议

- 本项目为个人同人兴趣与技术学习作品，与东映动画（Toei Animation）、万代及 Google 官方无任何隶属关系；角色设定版权归原作者与版权方所有。
- 仓库内不分发任何商业动画原声音频与第三方画师原图。
- 代码部分采用 [MIT License](LICENSE) 开源。
