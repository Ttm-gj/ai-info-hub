# AI 情报站（AI Info Hub）

面向 **电脑三栏工作台 + 安卓桌面图标（PWA）+ 后续公开平台** 设计的云端 AI 中文情报系统。

- **零本地 RSSHub 依赖**：全部采集源均为官方开放 API / 原生 RSS，可在 GitHub Actions 云端自动运行，**电脑关机也能每日自动更新**。
- **核心内置专题**：
  1. **GitHub 社区近期飙星项目**：基于 GitHub Search API 按「日均标星增速」排序，自动抓取 README 并翻译中文。
  2. **AIGC · AI 视频创作**：聚合 Hugging Face 文生/图生视频热榜、GitHub 视频生成开源仓库、中英文 AI 视频资讯。
  3. **免费额度 / AI 新品 / 大模型与论文**：整合 OpenAI、Google AI、Hugging Face、Cloudflare、GitHub Blog、Product Hunt、Hacker News、量子位、V2EX。
  4. **自定义关键词主动追踪**：支持在界面内添加新关键词，自动通过全网搜索源与 GitHub 每日追踪并翻译。

## 快速使用

- **本地电脑 / 同 Wi-Fi 手机预览**：双击 [启动AI情报站.bat](file:///E:/信息收集/ai-info-hub/启动AI情报站.bat)（访问 `http://127.0.0.1:8780/`）。
- **部署到 GitHub 云端 + 安装安卓桌面图标**：按 [DEPLOY_GUIDE.md](file:///E:/信息收集/ai-info-hub/DEPLOY_GUIDE.md) 操作（约 5 分钟，完全免费）。
- **设计系统规范**：[MASTER.md](file:///E:/信息收集/ai-info-hub/design-system/ai-info-hub/MASTER.md)（基于 `ui-ux-pro-max` 与 `frontend-design` 构建）。
