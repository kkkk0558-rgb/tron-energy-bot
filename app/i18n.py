"""机器人多语言文案（中文 / English）。管理员专用消息仅中文。

用法：tr(lang, "key", **kwargs)。新增文案时两种语言都要提供。
"""

SEP = "━━━━━━━━━━━━━━"

T: dict[str, tuple[str, str]] = {
    # ---------- 按钮 ----------
    "btn_energy": ("🔋 能量闪租", "🔋 Energy Rental"),
    "btn_swap": ("💹 TRX 闪兑", "💹 TRX Swap"),
    "btn_package": ("👑 笔数套餐", "👑 Tx Packages"),
    "btn_hosting": ("✅ 我的托管", "✅ My Hosting"),
    "btn_premium": ("✈️ 飞机会员", "✈️ TG Premium"),
    "btn_query": ("🔍 地址查询", "🔍 Address Lookup"),
    "btn_me": ("👤 个人中心", "👤 My Account"),
    "btn_orders": ("📋 我的订单", "📋 My Orders"),
    "btn_back": ("« 返回主菜单", "« Main Menu"),
    "btn_back_me": ("« 个人中心", "« My Account"),
    "btn_ebuy": ("💳 余额购买（指定地址）", "💳 Buy with Balance (any address)"),
    "btn_bw": ("📶 带宽租赁", "📶 Bandwidth"),
    "btn_est": ("🧮 能量计算", "🧮 Energy Calculator"),
    "btn_refresh": ("🔄 刷新汇率", "🔄 Refresh Rate"),
    "btn_topup": ("💰 充值", "💰 Top Up"),
    "btn_withdraw": ("💸 提现", "💸 Withdraw"),
    "btn_ledger": ("🧾 余额明细", "🧾 Balance History"),
    "btn_wlist": ("📤 提现记录", "📤 Withdrawals"),
    "btn_coupon": ("🧧 领红包", "🧧 Redeem Code"),
    "btn_adv": ("💳 TRX 预支", "💳 TRX Advance"),
    "btn_lang": ("🌐 English", "🌐 中文"),
    "btn_pay_bal": ("💳 余额支付（余额 {bal}）", "💳 Pay with Balance ({bal})"),
    "btn_pay_trx": ("🔗 TRX 转账支付", "🔗 Pay with TRX"),
    "btn_pay_usdt": ("💵 USDT 转账支付", "💵 Pay with USDT"),
    "btn_topup_low": ("💰 余额不足（{bal}），去充值", "💰 Low balance ({bal}), top up"),
    "btn_buy_pkg": ("👑 购买套餐", "👑 Buy Package"),
    "btn_again": ("🔋 再买一单", "🔋 Buy Again"),
    "btn_rent": ("🔋 租能量", "🔋 Rent Energy"),
    "btn_query_again": ("🔍 再查一个", "🔍 Look Up Another"),
    "btn_withdraw_all": ("全部提现", "Withdraw All"),
    "btn_custom": ("✏️ 自定义金额", "✏️ Custom Amount"),
    "btn_trx_topup": ("🔗 TRX 充值", "🔗 Top up with TRX"),
    "btn_usdt_topup": ("💵 USDT 充值", "💵 Top up with USDT"),
    "btn_ar_on": ("🔁 开启自动续费 {addr}", "🔁 Auto-renew ON {addr}"),
    "btn_ar_off": ("⏸ 关闭自动续费 {addr}", "⏸ Auto-renew OFF {addr}"),
    "btn_private": ("💬 私聊下单", "💬 Order in Private Chat"),
    "btn_adv_go": ("✅ 申请预支", "✅ Request Advance"),

    # ---------- 通用 ----------
    "welcome": (
        "🔋 <b>能量闪租</b>　转账即到，到期回收\n"
        "💹 <b>TRX 闪兑</b>　USDT ⇄ TRX 双向\n"
        "👑 <b>笔数套餐</b>　用 1 笔扣 1 笔，不限时\n"
        "✅ <b>智能托管</b>　自动补能，可自动续费\n"
        "✈️ <b>飞机会员</b>　价格优惠，快速开通\n"
        "💰 <b>余额支付</b>　支持 TRX / USDT，可给任意地址买能量\n"
        f"{SEP}\n"
        "⚠️ 直接转账时结果发往<b>付款地址</b>\n请勿从交易所提币直转",
        "🔋 <b>Energy Rental</b>　instant, auto-reclaimed\n"
        "💹 <b>TRX Swap</b>　USDT ⇄ TRX both ways\n"
        "👑 <b>Tx Packages</b>　pay per transfer, no expiry\n"
        "✅ <b>Smart Hosting</b>　auto top-up & auto-renew\n"
        "✈️ <b>TG Premium</b>　great price, fast delivery\n"
        "💰 <b>Balance</b>　TRX / USDT, buy energy for any address\n"
        f"{SEP}\n"
        "⚠️ Direct transfers deliver to the <b>sending address</b>.\nDo not send directly from an exchange.",
    ),
    "welcome_title": ("TRON 能量 · 闪兑", "TRON Energy · Swap"),
    "welcome_sub": ("24 小时自动", "24/7 automatic"),
    "err": ("❌ {msg}", "❌ {msg}"),
    "addr_invalid": ("地址格式不正确，请重新发送：", "Invalid address, please send again:"),
    "plan_changed": ("套餐已更新，请重新选择", "Plans have changed, please choose again"),
    "stale": ("该操作已过期，请重新开始", "This action has expired, please start over"),
    "send_addr": ("请发送 TRON 地址（T 开头）：", "Please send a TRON address (starts with T):"),
    "working": ("⏳ 处理中…", "⏳ Processing…"),

    # ---------- 能量 ----------
    "energy_title": ("能量闪租", "Energy Rental"),
    "energy_line": ("<code>{trx} TRX</code>  →  <b>{energy}</b> 能量 · {hours}h{flag}",
                    "<code>{trx} TRX</code>  →  <b>{energy}</b> energy · {hours}h{flag}"),
    "soldout": ("（缺货）", " (sold out)"),
    "energy_direct": (
        "<b>① 直接转账</b>　能量发往付款地址\n转<b>整数</b>金额到（点击复制）：\n<code>{addr}</code>\n"
        "约 10~30 秒到账，到期自动回收\n\n<b>② 余额购买</b>　可指定任意接收地址\n适合从交易所转账的用户 ↓",
        "<b>① Direct transfer</b>　energy goes to the sender\nSend the <b>exact whole</b> amount to (tap to copy):\n"
        "<code>{addr}</code>\nDelivered in ~10-30s, reclaimed at expiry\n\n<b>② Pay with balance</b>　any receiving address\n"
        "Best if you withdraw from an exchange ↓",
    ),
    "energy_soldout": (
        "⚠️ <b>能量暂时缺货</b>，暂停直接转账购买，请稍后再试。\n（此时转账将自动原路退回）",
        "⚠️ <b>Energy temporarily sold out.</b> Direct purchase is paused, please try later.\n"
        "(Payments sent now will be refunded automatically)",
    ),
    "ebuy_title": ("余额购买能量", "Buy Energy with Balance"),
    "ebuy_head": ("当前余额　<b>{bal}</b> TRX{disc}\n\n请选择套餐 ↓", "Balance　<b>{bal}</b> TRX{disc}\n\nChoose a plan ↓"),
    "disc_note": ("　·　会员价 -{pct}%", "　·　member price -{pct}%"),
    "ebuy_btn": ("{energy} 能量 / {hours}h — {price} TRX", "{energy} energy / {hours}h — {price} TRX"),
    "ebuy_pick": ("已选择 {energy} 能量 / {hours}h（{price} TRX）\n\n请发送<b>接收能量</b>的地址：",
                  "Selected {energy} energy / {hours}h ({price} TRX)\n\nSend the <b>receiving</b> address:"),
    "ebuy_ok": ("✅ 已向 <code>{addr}</code> 委托 <b>{energy}</b> 能量，{hours} 小时后自动回收。\n余额：{bal} TRX",
                "✅ Delegated <b>{energy}</b> energy to <code>{addr}</code> for {hours}h.\nBalance: {bal} TRX"),

    # ---------- 带宽 ----------
    "bw_title": ("带宽租赁", "Bandwidth Rental"),
    "bw_head": ("带宽用于普通 TRX 转账等，不足时会燃烧 TRX。\n当前余额　<b>{bal}</b> TRX\n\n请选择套餐 ↓",
                "Bandwidth covers plain TRX transfers; without it TRX is burned.\nBalance　<b>{bal}</b> TRX\n\nChoose a plan ↓"),
    "bw_btn": ("{bw} 带宽 / {hours}h — {price} TRX", "{bw} bandwidth / {hours}h — {price} TRX"),
    "bw_pick": ("已选择 {bw} 带宽 / {hours}h（{price} TRX）\n\n请发送接收地址：",
                "Selected {bw} bandwidth / {hours}h ({price} TRX)\n\nSend the receiving address:"),
    "bw_ok": ("✅ 已向 <code>{addr}</code> 委托 <b>{bw}</b> 带宽，{hours} 小时后自动回收。\n余额：{bal} TRX",
              "✅ Delegated <b>{bw}</b> bandwidth to <code>{addr}</code> for {hours}h.\nBalance: {bal} TRX"),

    # ---------- 能量计算 ----------
    "est_title": ("能量计算", "Energy Calculator"),
    "est_prompt": ("发送 USDT <b>收款方</b>地址，计算一笔转账需要多少能量：",
                   "Send the USDT <b>recipient</b> address to estimate the energy needed:"),
    "est_result": (
        "收款方 <code>{addr}</code>\n{SEP}\n{kind}\n一笔 USDT 转账约需 <b>{need}</b> 能量\n{advice}",
        "Recipient <code>{addr}</code>\n{SEP}\n{kind}\nOne USDT transfer needs about <b>{need}</b> energy\n{advice}",
    ),
    "est_old": ("✅ 对方已持有 USDT", "✅ Recipient already holds USDT"),
    "est_new": ("🆕 对方从未持有 USDT（新地址，消耗翻倍）", "🆕 Recipient never held USDT (new address, double cost)"),
    "est_plan": ("推荐套餐：<b>{trx} TRX → {energy} 能量</b>", "Recommended: <b>{trx} TRX → {energy} energy</b>"),
    "est_noplan": ("暂无足够能量的单个套餐，可购买两份或联系客服。", "No single plan is large enough; buy two or contact support."),

    # ---------- 闪兑 ----------
    "swap_title": ("TRX 闪兑", "TRX Swap"),
    "swap_sub": ("实时汇率", "live rate"),
    "swap_rate": ("<code>  1 USDT</code> ≈ <b>{t}</b> TRX\n<code>100 TRX </code> ≈ <b>{u}</b> USDT\n<i>已含 {fee}% 手续费，以实际成交为准</i>",
                  "<code>  1 USDT</code> ≈ <b>{t}</b> TRX\n<code>100 TRX </code> ≈ <b>{u}</b> USDT\n<i>{fee}% fee included; final rate on execution</i>"),
    "swap_norate": ("⚠️ 汇率暂时无法获取，请稍后再试", "⚠️ Rate unavailable, please try again later"),
    "swap_body": (
        "▸ 转入 <b>USDT</b>(TRC20) ≥ {mu}　→ 自动返 TRX\n▸ 转入 <b>TRX</b> ≥ {mt}　→ 自动返 USDT\n"
        "<i>（TRX 金额与能量套餐相同时按能量处理）</i>\n\n收款地址（点击复制）：\n<code>{addr}</code>",
        "▸ Send <b>USDT</b>(TRC20) ≥ {mu}　→ receive TRX\n▸ Send <b>TRX</b> ≥ {mt}　→ receive USDT\n"
        "<i>(TRX amounts equal to an energy plan are treated as energy purchases)</i>\n\nAddress (tap to copy):\n<code>{addr}</code>",
    ),

    # ---------- 套餐 / 托管 ----------
    "pkg_title": ("笔数套餐", "Tx Packages"),
    "pkg_sub": ("智能托管", "smart hosting"),
    "pkg_body": (
        "绑定你的地址后，系统始终为它保持\n<b>一笔 USDT 转账</b>所需的能量\n\n▸ 转一笔，自动扣 1 笔并立即补充\n"
        "▸ 不限时间，用完为止\n▸ 支持余额 / TRX / USDT 支付，可开启自动续费{disc}\n\n请选择套餐 ↓",
        "Bind your address and we always keep enough energy\nfor <b>one USDT transfer</b> on it\n\n"
        "▸ Each transfer uses 1 credit, refilled instantly\n▸ No expiry\n"
        "▸ Pay with balance / TRX / USDT, optional auto-renew{disc}\n\nChoose a package ↓",
    ),
    "pkg_btn": ("{count} 笔 — {price} TRX", "{count} txs — {price} TRX"),
    "pkg_pick": ("已选择 <b>{count} 笔</b>（{price} TRX）\n\n请发送需要托管的 TRON 地址（T 开头）：",
                 "Selected <b>{count} txs</b> ({price} TRX)\n\nSend the TRON address to host (starts with T):"),
    "pkg_desc": ("笔数套餐 <b>{count} 笔</b> · {price} TRX\n托管地址：<code>{addr}</code>",
                 "Package <b>{count} txs</b> · {price} TRX\nAddress: <code>{addr}</code>"),
    "pkg_paid": ("✅ 余额支付成功，已为 <code>{addr}</code> 开通 <b>{count}</b> 笔托管。\n余额：{bal} TRX",
                 "✅ Paid with balance. <b>{count}</b> txs activated for <code>{addr}</code>.\nBalance: {bal} TRX"),
    "pkg_nostock": ("⚠️ 能量库存不足，暂停销售笔数套餐，请稍后再试。", "⚠️ Energy sold out; packages are paused, please try later."),
    "hosting_title": ("我的托管", "My Hosting"),
    "hosting_none": ("你还没有托管地址，购买笔数套餐后自动开启智能托管。", "No hosted address yet. Buy a package to start."),
    "hosting_line": ("<code>{addr}</code>\n剩余 <b>{left}</b> 笔　{state}　{ar}", "<code>{addr}</code>\n<b>{left}</b> txs left　{state}　{ar}"),
    "st_ready": ("⚡ 能量就绪", "⚡ ready"),
    "st_filling": ("⏳ 补能中", "⏳ refilling"),
    "st_empty": ("⚪ 已用完", "⚪ used up"),
    "ar_on": ("🔁 自动续费", "🔁 auto-renew"),
    "ar_set_on": ("已开启自动续费：笔数用完时从余额续购 {count} 笔", "Auto-renew on: {count} txs will be bought from balance when used up"),
    "ar_set_off": ("已关闭自动续费", "Auto-renew off"),

    # ---------- 会员 ----------
    "prem_title": ("Telegram 会员", "Telegram Premium"),
    "prem_body": ("官方会员，下单后人工快速开通\n\n请选择时长 ↓", "Official Premium, delivered manually shortly after payment\n\nChoose a duration ↓"),
    "prem_btn": ("{months} 个月 — {price} TRX", "{months} months — {price} TRX"),
    "prem_ask": ("请发送需要开通会员的 Telegram 用户名（如 @username）：", "Send the Telegram username to upgrade (e.g. @username):"),
    "prem_bad": ("用户名格式不正确，请重新发送：", "Invalid username, please send again:"),
    "prem_desc": ("飞机会员 <b>{months} 个月</b> · {price} TRX\n开通账号：@{user}", "TG Premium <b>{months} months</b> · {price} TRX\nAccount: @{user}"),
    "prem_paid": ("✅ 余额支付成功，正在为 @{user} 开通 {months} 个月会员，请稍候。\n余额：{bal} TRX",
                  "✅ Paid with balance. Upgrading @{user} for {months} months shortly.\nBalance: {bal} TRX"),
    "pay_choose": ("{desc}\n\n请选择支付方式：", "{desc}\n\nChoose a payment method:"),

    # ---------- 订单支付 ----------
    "order_title": ("订单 #{id}", "Order #{id}"),
    "pay_text": (
        "{target}时限　{ttl} 分钟内支付\n{SEP}\n请转账<b>精确金额</b>（点击复制）：\n<code>{amount}</code> {cur}\n\n"
        "收款地址（点击复制）：\n<code>{addr}</code>\n{SEP}\n⚠️ 小数尾数用于识别订单，<b>请勿修改</b>\n到账后自动处理，可在「📋 我的订单」查看",
        "{target}Pay within {ttl} minutes\n{SEP}\nSend the <b>exact amount</b> (tap to copy):\n<code>{amount}</code> {cur}\n\n"
        "To address (tap to copy):\n<code>{addr}</code>\n{SEP}\n⚠️ The decimals identify your order, <b>do not change them</b>\n"
        "Processed automatically; see 「📋 My Orders」",
    ),
    "pay_target": ("目标　<code>{t}</code>\n", "Target　<code>{t}</code>\n"),
    "pay_usdt_note": ("\n<i>USDT 价格按当前汇率折算</i>", "\n<i>USDT price converted at the current rate</i>"),

    # ---------- 个人中心 ----------
    "me_title": ("个人中心", "My Account"),
    "me_body": (
        "用户 ID　<code>{uid}</code>\n账户余额　<b>{bal}</b> TRX\n会员等级　{vip}\n{SEP}\n"
        "🎁 <b>邀请返佣</b>　好友每笔消费返 <b>{ref}%</b>\n已邀请　<b>{invited}</b> 人\n累计返佣　<b>{earned}</b> TRX\n\n"
        "专属邀请链接（点击复制）：\n<code>{link}</code>",
        "User ID　<code>{uid}</code>\nBalance　<b>{bal}</b> TRX\nMember level　{vip}\n{SEP}\n"
        "🎁 <b>Referral</b>　earn <b>{ref}%</b> of friends' spending\nInvited　<b>{invited}</b>\nEarned　<b>{earned}</b> TRX\n\n"
        "Your invite link (tap to copy):\n<code>{link}</code>",
    ),
    "vip_none": ("普通", "Standard"),
    "vip_level": ("享 {pct}% 折扣", "{pct}% off"),
    "vip_next": ("（再消费 {need} TRX 享 {pct}%）", " (spend {need} more TRX for {pct}%)"),
    "lang_set": ("已切换为中文", "Switched to English"),

    "topup_title": ("余额充值", "Top Up"),
    "topup_choose": ("选择充值方式：\n▸ TRX：按金额入账（最低 {min} TRX）\n▸ USDT：按到账时汇率折算 TRX（扣 {fee}% 手续费）",
                     "Choose how to top up:\n▸ TRX: credited 1:1 (min {min} TRX)\n▸ USDT: converted to TRX at arrival ({fee}% fee)"),
    "topup_amount": ("选择 {cur} 金额，或自定义 ↓", "Choose a {cur} amount, or enter a custom one ↓"),
    "topup_custom": ("请发送充值金额（{cur}，整数）：", "Send the top-up amount ({cur}, whole number):"),
    "topup_bad": ("请输入有效的整数金额：", "Please enter a valid whole number:"),

    "ledger_title": ("余额明细", "Balance History"),
    "ledger_sub": ("最近 15 条", "last 15"),
    "ledger_none": ("暂无余额变动记录。", "No balance changes yet."),
    "orders_title": ("我的订单", "My Orders"),
    "orders_sub": ("最近 10 笔", "last 10"),
    "orders_none": ("暂无订单。", "No orders yet."),
    "bal_mark": ("（余额）", " (balance)"),

    # ---------- 地址查询 ----------
    "query_title": ("地址查询", "Address Lookup"),
    "query_prompt": ("请发送要查询的 TRON 地址：", "Send a TRON address to look up:"),
    "query_fail": ("查询失败，请稍后再试", "Lookup failed, please try again later"),
    "query_inactive": ("<code>{addr}</code>\n\n该地址<b>未激活</b>，需先转入少量 TRX 激活后才能接收能量。",
                       "<code>{addr}</code>\n\nThis address is <b>not activated</b>. Send a little TRX to activate it first."),
    "query_body": (
        "<code>{addr}</code>\n{SEP}\nTRX　　<b>{trx}</b>\nUSDT　 <b>{usdt}</b>\n能量　　<b>{energy}</b>\n带宽　　<b>{bw}</b>\n{SEP}\n{need}",
        "<code>{addr}</code>\n{SEP}\nTRX　　<b>{trx}</b>\nUSDT　 <b>{usdt}</b>\nEnergy　<b>{energy}</b>\nBandwidth <b>{bw}</b>\n{SEP}\n{need}",
    ),
    "query_enough": ("✅ 足够一笔 USDT 转账", "✅ Enough for one USDT transfer"),
    "query_short": ("❌ 不足一笔 USDT 转账", "❌ Not enough for one USDT transfer"),

    # ---------- 提现 ----------
    "wd_title": ("余额提现", "Withdraw"),
    "wd_low": ("当前余额 <b>{bal}</b> TRX\n最低提现 {min} TRX，余额不足。", "Balance <b>{bal}</b> TRX\nMinimum withdrawal is {min} TRX."),
    "wd_head": ("可提余额　<b>{bal}</b> TRX\n最低提现　{min} TRX\n手续费　　{fee} TRX / 笔\n{SEP}\n请发送提现金额（TRX）：",
                "Available　<b>{bal}</b> TRX\nMinimum　{min} TRX\nFee　{fee} TRX each\n{SEP}\nSend the amount to withdraw (TRX):"),
    "wd_range": ("请输入 {min} ~ {max} 之间的金额：", "Enter an amount between {min} and {max}:"),
    "wd_addr": ("请发送收款的 TRON 地址（T 开头）：", "Send the receiving TRON address (starts with T):"),
    "wd_ok_title": ("提现申请已提交", "Withdrawal submitted"),
    "wd_ok": ("提现金额　<b>{amt}</b> TRX\n手续费　　{fee} TRX\n实际到账　<b>{net}</b> TRX\n收款地址　<code>{addr}</code>\n{SEP}\n⏳ 等待人工审核，打款后会通知你",
              "Amount　<b>{amt}</b> TRX\nFee　{fee} TRX\nYou receive　<b>{net}</b> TRX\nTo　<code>{addr}</code>\n{SEP}\n⏳ Pending review; you'll be notified once paid"),
    "wlist_title": ("提现记录", "Withdrawals"),
    "wlist_none": ("暂无提现记录。", "No withdrawals yet."),
    "wlist_reason": ("\n原因：{r}", "\nReason: {r}"),

    # ---------- 红包 / 预支 ----------
    "coupon_title": ("领红包", "Redeem Code"),
    "coupon_prompt": ("请发送红包码：", "Send your code:"),
    "adv_title": ("TRX 预支", "TRX Advance"),
    "adv_body": (
        "地址 TRX 不够支付手续费？先借 <b>{amt} TRX</b> 给你的地址。\n{SEP}\n▸ 地址需持有 ≥ {min} USDT\n▸ 待还 {owe} TRX（含手续费 {fee}）\n"
        "▸ 之后从该地址向本服务转入 USDT 闪兑时<b>自动扣还</b>\n▸ 每个地址/账号同时只能一笔",
        "Not enough TRX for fees? We lend <b>{amt} TRX</b> to your address.\n{SEP}\n▸ Address must hold ≥ {min} USDT\n"
        "▸ You owe {owe} TRX (incl. {fee} fee)\n▸ <b>Repaid automatically</b> when that address later swaps USDT with us\n"
        "▸ One open advance per address/account",
    ),
    "adv_off": ("暂未开放 TRX 预支。", "TRX advance is not available."),
    "adv_open": ("你有一笔未还的预支：{owe} TRX → <code>{addr}</code>\n从该地址转入 USDT 闪兑即可自动归还。",
                 "You have an open advance: {owe} TRX → <code>{addr}</code>\nSwap USDT from that address to repay automatically."),

    # ---------- 群组 ----------
    "group_price": ("⚡ <b>价格表</b>\n{SEP}\n{energy}\n{SEP}\n{rate}\n\n私聊机器人下单 ↓", "⚡ <b>Price list</b>\n{SEP}\n{energy}\n{SEP}\n{rate}\n\nOrder in private chat ↓"),
    "group_help": ("在群里可用：\n/price 查看价格\n/query 地址 查询地址能量\n下单请私聊机器人 ↓",
                   "In groups:\n/price — prices\n/query ADDRESS — look up an address\nPlace orders in private chat ↓"),
}

STATUS = {
    "pending": ("⏳待支付", "⏳pending"), "paid": ("💰已付款", "💰paid"), "done": ("✅完成", "✅done"),
    "expired": ("⌛已过期", "⌛expired"), "cancelled": ("✖️已取消", "✖️cancelled"), "refunded": ("↩️已退款", "↩️refunded"),
}
WSTATUS = {"pending": ("⏳审核中", "⏳in review"), "processing": ("⏳打款中", "⏳paying"),
           "done": ("✅已到账", "✅paid"), "rejected": ("❌已驳回", "❌rejected")}
REASON = {"topup": ("充值", "top-up"), "purchase": ("消费", "purchase"), "refund": ("退回", "refund"),
          "commission": ("返佣", "referral"), "admin": ("调整", "adjustment"), "withdraw": ("提现", "withdrawal"),
          "coupon": ("红包", "code")}
KIND = {"package": ("笔数套餐", "Package"), "premium": ("飞机会员", "Premium"), "energy": ("能量", "Energy"),
        "bandwidth": ("带宽", "Bandwidth"), "topup": ("充值", "Top-up")}


def _i(lang: str) -> int:
    return 0 if lang == "zh" else 1


def tr(lang: str, key: str, **kw) -> str:
    s = T[key][_i(lang)]
    return s.format(SEP=SEP, **kw) if (kw or "{SEP}" in s) else s


def pick(table: dict, key: str, lang: str) -> str:
    v = table.get(key)
    return v[_i(lang)] if v else key


def detect(language_code: str | None) -> str:
    return "zh" if (language_code or "zh").lower().startswith("zh") else "en"
