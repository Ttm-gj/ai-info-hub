# 5 分钟把「AI 情报站」部署到云端并安装成安卓桌面图标

部署完成后，**即使电脑完全关机**，GitHub 云端也会在每天 **北京时间 08:00 和 20:00** 自动采集最新情报（包含 **GitHub 近期飙星项目**、**AIGC 视频创作**、**AI 新品与免费额度**）、全量翻译为中文并自动发布到你的专属网址。

---

## 第一步：在 GitHub 新建仓库并推送代码

1. 登录你的 GitHub，点击右上角 `+` → **New repository**：
   - Repository name 填：`ai-info-hub`（可自定义）
   - 选 **Public**（公开仓库免费支持 GitHub Pages；若未来准备公开给他人使用也建议选 Public）
   - 不要勾选 Add README，直接点 **Create repository**。
2. 在本机 PowerShell 中执行以下命令（把 `你的GitHub用户名` 替换成你自己的用户名）：

```powershell
cd "E:\信息收集\ai-info-hub"
git init -b main
git add .
git commit -m "feat: initial AI Info Hub PWA and cloud collector"
git remote add origin https://github.com/你的GitHub用户名/ai-info-hub.git
git push -u origin main
```

---

## 第二步：开启 GitHub Pages（一键启用云端托管）

1. 打开你刚建好的 GitHub 仓库页面，点击顶部 **Settings** → 左侧 **Pages**。
2. 在 **Build and deployment → Source** 下拉菜单中，选择 **GitHub Actions**。
3. 点击仓库顶部 **Actions** → 选中左侧 `Daily AI Info Hub Update & Deploy` → 点击右侧 **Run workflow** 手动触发首次云端构建。
4. 等待约 1~2 分钟变绿后，页面上就会显示你的专属 HTTPS 访问地址：
   `https://你的GitHub用户名.github.io/ai-info-hub/`

---

## 第三步：在安卓手机上安装为独立桌面图标（PWA）

1. 在安卓手机上用 **Chrome** 或 **Edge** 浏览器打开上述 HTTPS 网址。
2. 你会看到页面顶部自动出现 **`装到桌面`** 按钮（或点击浏览器右上角 `⋮` 菜单 → **安装应用 / 添加到主屏幕**）。
3. 确认安装后，手机桌面就会出现 **「AI情报站」** 独立应用图标：
   - 全屏打开、无浏览器地址栏，底部 4 个原生风格导航栏（今日推送 / 全部分类 / 关键词 / 收藏）；
   - 所有条目均为全中文标题与正文，点击 **`打开原网站`** 可直接跳转到 GitHub / Hugging Face / 官方博客原文；
   - 按安卓系统返回键可平滑退出文章阅读页回到列表。

---

## 第四步（可选）：直接从安卓手机增删云端采集关键词

1. 在电脑端或修改 `backend/config.json` 推送到 GitHub 即可新增云端关键词。
2. 如果希望**完全不碰电脑、直接用安卓桌面应用增删关键词并立即触发抓取**：
   - 在 GitHub 右上角头像 → Settings → Developer settings → Personal access tokens → Fine-grained tokens → 新建一个仅限 `ai-info-hub` 仓库、带 **Contents (Read & Write)** 与 **Actions (Read & Write)** 权限的 Token；
   - 打开安卓上的「AI情报站」→ 底部 **`关键词`** → **`管理 / 新增关键词与云端同步`** → 展开底部「手机端直连 GitHub 云端同步」，填入 `你的用户名/ai-info-hub` 与 Token 并保存即可。
