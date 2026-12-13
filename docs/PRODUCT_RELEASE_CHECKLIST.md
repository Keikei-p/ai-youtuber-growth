# Mirai Production OS — 販売前チェックリスト

## 0. Internal creator runtime (free/local acceptance)

- [x] Local ComfyUI SDXL API client and existing-Portable lazy start
- [x] Explicit ComfyUI / SDXL startup and connection action in the desktop dashboard
- [x] AI Studio displays ComfyUI API and checkpoint readiness separately
- [x] No paid video provider is required; local FFmpeg motion remains the fallback
- [x] Three-video local acceptance action explicitly uses upload=false
- [ ] Existing ComfyUI Portable + SDXL checkpoint real inference on the owner's PC
- [ ] Three real MP4s pass technical and editorial quality gates on the owner's PC
- [ ] Restart/reopen the packaged Windows app and verify settings persistence

Internal beta acceptance does not mean commercial/store release approval. Public YouTube uploads remain a separate explicit action.

## 1. 製品品質
- [ ] Windowsの新規PC環境でワンクリック導入テスト
- [ ] 24時間以上の完全自動運転テスト
- [ ] スリープ復帰・再起動・ネット断からの自動復旧
- [ ] YouTube privateで連続投稿テスト
- [ ] CPU/GPU/RAMの最低・推奨要件を実測
- [ ] 生成ON/OFF各構成で性能測定
- [ ] 旧バージョンからの自動更新/ロールバック

## 2. 軽量化
- [x] 生成が必要な時だけOllama/VOICEVOX/Studioを起動
- [x] ダッシュボードの重い診断をキャッシュ
- [x] バックグラウンド時のUIポーリングを削減
- [ ] 動画・画像キャッシュの自動整理を実機確認
- [ ] GTX 1070級 / 内蔵GPU / Cloud Workerで実測比較

## 3. セキュリティ
- [x] APIキー・OAuth tokenをGit管理対象外
- [x] サポート診断は秘密情報を除外
- [ ] 自動更新に署名・改ざん検知
- [ ] リモート操作の認証方式を販売版として確定
- [ ] Cloud Worker公開時のTLS/認証を本番構成で検証

## 4. 法務・権利
- [ ] 利用規約を正式化
- [ ] プライバシーポリシーを正式化
- [ ] 特商法表示（必要な販売形態の場合）
- [ ] 返金・解約条件
- [ ] 第三者ライセンス最終確認
- [ ] VOICEVOX/各生成AI/モデルの商用利用条件確認
- [ ] BGM・フォント・素材ライセンス確認

## 5. 販売
- [ ] 製品名・ロゴ・価格プラン確定
- [ ] Trial / Free / Pro等の機能境界
- [ ] ライセンス/サブスクリプション管理
- [ ] 決済
- [ ] 領収書・税対応
- [ ] サポート窓口
- [ ] FAQ / 初回セットアップガイド
- [ ] 障害情報・リリースノート

## 6. Windows配布
- [x] PyInstallerベースのビルド入口
- [ ] コード署名証明書
- [ ] インストーラー
- [ ] アンインストール
- [ ] ユーザーデータをアップデートで消さない
- [ ] ESET/Defender等で誤検知テスト

## 7. スマホ
- [x] モバイル専用の軽量コントローラーUI
- [x] 端末ペアリングtoken認証（PC側はSHA-256のみ保存）
- [x] Capacitor 8アプリソース
- [ ] Androidネイティブプロジェクト生成・本番署名（CIではdebug APKビルドを自動検証）
- [ ] Google Play提出時はAndroid 16 / API 36以上をtarget
- [ ] iOSネイティブプロジェクト生成・Apple Signing
- [ ] App Store ConnectへPrivacy Policy URLを設定
- [ ] Push通知
- [ ] App Store / Google Play用スクリーンショット・説明文・プライバシー申告
- [ ] ストア審査
- [ ] 将来Mirai独自アカウントを導入する場合、アプリ内アカウント削除を実装
- [ ] Google Playでアカウントを導入する場合、アプリ外の削除申請導線も用意
- [x] 接続tokenをiOS Keychain / Android Keystoreへ保存

## 8. リリース判定
正式販売は「動く」だけではなく、導入・更新・復旧・権利・決済・サポートを含めて判断する。
