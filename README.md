# Sis001DLder

Sis001 掲示板からキーワードに一致するタイトルを検索し、詳細情報とトップ画像を 3×3 グリッドで表示するローカル Web アプリ。

## 動作要件

- Python 3.10+
- [nodriver](https://github.com/ultrafunkamsterdam/nodriver) (`pip install nodriver`)
- Google Chrome（インストール済みであること）

## セットアップ

```bash
pip install nodriver
python app.py --host 0.0.0.0
```

ブラウザで `http://127.0.0.1:8765/` を開く。

## オプション

| オプション | 説明 |
|-----------|------|
| `--port PORT` | リッスンポート（デフォルト: 8765） |
| `--host HOST` | バインドアドレス（`0.0.0.0` で全インターフェース） |
| `--proxy URL` | プロキシ URL（例: `http://127.0.0.1:8080`） |
| `--headless` | headless モードで Chrome を起動（Cloudflare に検知される可能性あり） |

## バージョン

- **0.2.0** — 画像表示修正（サーバーサイドプロキシ、ホスト名チェック緩和）
- **0.1.0** — 初回リリース
