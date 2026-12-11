# リリース手順（PyPI）

PyPI への公開は GitHub Actions の `.github/workflows/publish.yml` で行います。
`v` で始まるタグを push すると、テストとビルドのあと、environment `pypi` の承認を待ち、
Trusted Publishing（OIDC）で公開します。PyPI の API トークンは使いません。

## 初回だけの準備

### 1. PyPI アカウント

1. https://pypi.org/account/register/ でアカウントを作り、メールアドレスを確認します。
2. Account settings で 2 要素認証を有効にします（公開には必須です）。リカバリーコードを保管してください。

### 2. Trusted Publisher（pending publisher）の登録

https://pypi.org/manage/account/publishing/ の「Add a new pending publisher」で GitHub を選び、次のとおり入力します。

| 項目 | 値 |
|---|---|
| PyPI Project Name | `prflow` |
| Owner | `wkt84` |
| Repository name | `prflow` |
| Workflow name | `publish.yml` |
| Environment name | `pypi` |

- 値はワークフローと一致している必要があります。どれかが違うと公開時に認証エラーになります。
- pending publisher の登録だけでは名前は確保されません。最初の公開が成功した時点でプロジェクトが作られ、通常の publisher に切り替わります。

### 3. GitHub の environment

リポジトリの Settings → Environments → New environment で `pypi` を作り、次を設定します。

- **Required reviewers**: 自分（wkt84）を追加します。「Prevent self-review」はオフのままにします（自分の push を自分で承認するため）。
- **Deployment branches and tags**: 「Selected branches and tags」にして、tag の `v*` だけを許可します。

private リポジトリでは、無料プランだと Required reviewers を設定できません。リポジトリを public にしてから設定してください。

### 4. リポジトリの公開

Settings → General → Danger Zone → Change repository visibility で public にします。
公開前に、ドキュメント・PR・コミットメッセージに出したくない情報がないか確認してください。

## リリースのたびに行うこと

1. `prflow.py` の `__version__` を上げ、PR でマージします。規約（docs/agents-protocol.md）の推奨バージョンも合わせて更新します。
2. main の最新を取得し、タグを付けて push します。

   ```bash
   git switch main && git pull
   python3 prflow.py --version          # 例: prflow 0.1.0
   git tag v0.1.0
   git push origin v0.1.0
   ```

3. GitHub の Actions タブで `publish` ワークフローを開きます。`build` が成功すると `publish` が承認待ちになるので、
   「Review deployments」から `pypi` を承認します。
   タグとバージョンが一致しない場合、`build` が失敗し、公開されません。
4. 公開を確認します。

   ```bash
   uvx prflow@0.1.0 --version
   ```

## 注意

- PyPI では、同じバージョンを再アップロードできません。公開後に問題が見つかった場合は、バージョンを上げて出し直します
  （必要なら PyPI 上で問題の版を yank します）。
- 利用側（AGENTS.md）では、必ずバージョンを固定して使います。
