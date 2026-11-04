# 自动聚合适配完整流程图

依据2026-10-30的v63源码，使用确定性矢量排版生成，保留文字与箭头的可编辑源。没有修改程序规则、手机状态、Asana或后台，也没有创建定时任务。

- `auto_adaptation_v63_full.png`：3300×4706高清完整图。
- `auto_adaptation_v63_full.svg`：可编辑矢量源。
- `apk_detection_detail.png`：检测与APK查询局部图。
- `submit_replay_detail.png`：校验、接口及回放局部图。
- `log_review_detail.png`：定期复盘局部图。
- `content_manifest.json`：图中文字、日志保留策略及人工/可选状态标记。
- `render_flow.py`：可复现生成脚本，使用Pillow及macOS字体。

阅读顺序：①→②→③，向下到④，再向左⑤→⑥；虚线反馈进入下一批验证。阶段内卡片按条件执行，条件分支不是每包必经步骤。

定期复盘当前人工触发；局域网上传默认关闭。日志采集贯穿检测和回放，第⑤栏表示归档与样本汇集，并非到该阶段才开始采集。

已检查PNG可读取、SVG为有效XML、各文字块不超出卡片及面板边界，并进行整图及APK局部视觉检查。
