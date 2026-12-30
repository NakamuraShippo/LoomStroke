"""Japanese fallback for the MCP remote access UI (preferences and consent dialog).

Keys are the English source texts used in ``ui/dialogs/mcp_remote_preferences.py``
(domain ``LoomStrokeMcpPage``) and ``ui/dialogs/mcp_remote_consent_dialog.py``
(domain ``McpRemoteConsentDialog``). Other locales fall back to English.
"""

MCP_REMOTE_PAGE_JA = {
    "Remote access (advanced)": "リモート接続 (上級者向け)",
    (
        "Remote access can be reached from the internet, depending on your tunnel "
        "(for example Tailscale Funnel). Turn it off and stop the tunnel when you do "
        "not use it."
    ): (
        "トンネル (Tailscale Funnel など) の設定によっては、リモート接続はインターネットから"
        "到達できます。使わないときは無効にし、トンネルも止めてください。"
    ),
    "Enable remote access (OAuth)": "リモート接続を有効にする (OAuth)",
    "Public URL": "公開 URL",
    (
        "The HTTPS address your tunnel publishes. Remote clients connect to this "
        "address followed by /mcp."
    ): (
        "トンネルが公開する HTTPS のアドレス。リモートのクライアントは、"
        "この末尾に /mcp を付けたアドレスへ接続します。"
    ),
    "Local port": "ローカルのポート",
    "Local port on 127.0.0.1 that the tunnel forwards to.": (
        "トンネルの転送先になる 127.0.0.1 のポート。"
    ),
    "Let clients register themselves": "クライアントの自己登録を受け付ける",
    (
        "Needed when the client has no fields for a client ID and secret. Every "
        "connection still needs the pairing code and your approval."
    ): (
        "クライアント ID とシークレットの入力欄がないクライアントで必要です。"
        "どの接続にも、ペアリングコードとあなたの許可が必要なことは変わりません。"
    ),
    "Remote file roots": "リモート用の許可フォルダー",
    (
        "Semicolon-separated folders remote clients may read and write. Empty means "
        "no file access. Separate from the local file roots."
    ): (
        "リモートのクライアントが読み書きできるフォルダー (セミコロン区切り)。"
        "空のときはファイルを読み書きできません。ローカル用の許可フォルダーとは別です。"
    ),
    "Browse…": "参照…",
    "Select Remote File Root": "リモート用の許可フォルダーを選択",
    "Status": "状態",
    "Refresh": "更新",
    "Running": "実行中",
    "Not running": "停止中",
    "Not available": "利用できません",
    "Stopped: {error}": "停止中: {error}",
    "Connector URL": "コネクタの URL",
    "Copy": "コピー",
    "Add remote connection": "リモート接続を追加",
    "Register client…": "クライアントを登録…",
    "Connected clients": "接続済みのクライアント",
    "Name": "名前",
    "Access": "許可範囲",
    "Last used": "最終利用",
    "View": "閲覧",
    "Edit": "編集",
    "External services": "外部サービス",
    "Not approved yet": "未許可",
    "Remove": "削除",
    "Show call log": "呼び出し記録を表示",
    "The pairing code has expired.": "ペアリングコードの期限が切れました。",
    (
        "Pairing code: {code}\nEnter it on the connection page within {minutes}:{seconds}. "
        "The code works once."
    ): (
        "ペアリングコード: {code}\n残り {minutes}:{seconds} 以内に接続ページで入力してください。"
        "コードは 1 回だけ使えます。"
    ),
    "Register client": "クライアントを登録",
    "Name shown in the client list:": "クライアント一覧に表示する名前:",
    "Remove client": "クライアントを削除",
    (
        "Remove {name}? Its connection ends now, and it must be connected again "
        "with a new pairing code."
    ): (
        "{name} を削除しますか? 接続はすぐに切れ、使うには新しいペアリングコードで"
        "接続し直す必要があります。"
    ),
    "Remote call log": "リモートからの呼び出し記録",
    "No calls yet.": "まだ呼び出しはありません。",
    "LoomStroke MCP": "LoomStroke MCP",
    "Client registered": "クライアントを登録しました",
    (
        "Enter these in the client's OAuth settings. The secret is shown only now; "
        "LoomStroke keeps only a hash of it."
    ): (
        "これをクライアントの OAuth の設定に入力してください。シークレットは今だけ表示されます"
        "(LoomStroke はハッシュしか保存しません)。"
    ),
    "Client ID": "クライアント ID",
    "Client secret": "クライアントシークレット",
}

MCP_REMOTE_CONSENT_JA = {
    "Allow remote MCP connection?": "リモートからの MCP 接続を許可しますか?",
    (
        "A remote client entered the pairing code and asks to connect to "
        "LoomStroke.\n\nClient: {name}\nReturns to: {host}"
    ): (
        "リモートのクライアントがペアリングコードを入力し、LoomStroke への接続を求めています。"
        "\n\nクライアント: {name}\n戻り先: {host}"
    ),
    (
        "This client registered itself over the internet. Allow it only if you "
        "just started this connection yourself."
    ): (
        "このクライアントはインターネット経由で自分で登録しました。"
        "いまご自身で接続を始めた場合だけ許可してください。"
    ),
    "Allow the client to:": "クライアントに許可する操作:",
    "View documents, layers, and settings": "原稿・レイヤー・設定の閲覧",
    "Edit the open document": "開いている原稿の編集",
    "Use external services (ComfyUI, LLM) and change their connections": (
        "外部サービス (ComfyUI、LLM) の利用と接続先の変更"
    ),
    (
        "Remote calls use the remote file roots and always ask before external "
        "services are used. You can remove the client later in Preferences."
    ): (
        "リモートからの呼び出しはリモート用の許可フォルダーを使い、外部サービスを使う前には"
        "必ず確認します。クライアントは後から環境設定で削除できます。"
    ),
    "Allow": "許可",
    "Deny": "拒否",
}
