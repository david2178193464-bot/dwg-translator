# 工程图纸翻译工具（PDF / DXF / DWG → 中文）

工程图纸翻译网页工具：原文可保留或原位替换，中文译文叠加到图纸上，支持 PDF / DXF / DWG，带 OCR 兜底、AI 整图规划、AI 复核补漏、token 用量与费用估算。

## 在线使用（Streamlit Community Cloud）

1. 打开 https://share.streamlit.io ，用 GitHub 登录
2. New app → 选择仓库 `david2178193464-bot/dwg-translator`，分支 `main`，Main file 填 `app.py`
3. Deploy 后得到 `https://xxxx.streamlit.app` 公网链接
4. 使用时在左侧栏填自己的火山方舟 API Key 和接入点 ID（不要写进代码/仓库）

说明：
- 云端中文字体由 `packages.txt` 里的 `fonts-noto-cjk` 自动安装；本地运行优先用系统字体
- PDF OCR 依赖 `rapidocr_onnxruntime`，已写入 `requirements.txt`
- 云端无本地 D 盘，直接在页面上传 PDF / DXF / DWG 即可；输出文件可下载，不会长期保存
- 作者图使用 `assets/author.b64`（文本）内嵌，云端无需二进制图片

## 本地运行

```
pip install -r requirements.txt
streamlit run app.py
```
