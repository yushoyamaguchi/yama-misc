# FRR 8.3.1: zebra 再起動直後に ECMP が約 10 秒片系になる件の調査

調査日: 2026-12-10〜11（JST）。lab はこのディレクトリの構成（r1 が r2/r3 から fd00::100/128 を ECMP で受ける）。
zebra は `-A 127.0.0.1 -s 90000000 -r -K 30`。r1 の FRR を `kill $(pidof zebra bgpd staticd)`（SIGTERM）で落とし、watchfrr に再起動させて観測した。

## 結論

**zebra 8.3.x のバグ。** `-r` でカーネルに残した nexthop オブジェクトを、再起動した zebra が起動時に読み込むとき、
**ECMP グループの ID がメンバーの ID より小さい**と、そのグループの読み込みに失敗する。
その失敗処理の中で、先に読めていたほうのメンバー nexthop を zebra 自身がカーネルから削除してしまう。
カーネルはグループからそのメンバーを外すので、fd00::100 は片系になる。
bgpd が BGP を張り直して経路を入れ直すまで、この片系が続く（この lab では約 10 秒）。

- 直した commit（2 つあり、どちらも 8.4 から入っている。8.3 系には backport されていない）
  1. `35729f38fa` zebra: Add a timer to nexthop group deletion（PR #11417、master への merge は 2022-06-21）
     → 参照数が 0 になっても nexthop をすぐ消さず 180 秒保持する。これで**片系にならなくなる**（副次的な効果）
  2. `d7ac4c4d88` zebra: Introduce early route processing on the MetaQ（PR #11777、master への merge は 2022-08-19）
     → 起動時の経路の読み込みを nexthop グループの処理の後ろに並べる。これで**旧経路と新経路の二重化（-K まで残る）がなくなる**
- master にはさらに `f40a893cb2` zebra: Change ordering of startup to better control read in of nexthops
  （PR #23356、2026-10-11 merge、まだどのリリースにも入っていない）も入っていて、起動時の読み込み順そのものが整理されている
- 8.3.2 と stable/8.3 の最新（8bce49ae1f）にも、1 と 2 のどちらも入っていない

## 何が起きているか（コード: frr-8.3.1 の zebra/zebra_nhg.c）

1. 起動時、zebra はカーネルの nexthop を `RTM_GETNEXTHOP` でまとめて読む。カーネルは **ID の昇順**で返す。
   例: `23 (eth1)`、`24 group 23/25`、`25 (eth2)` の順になる
2. `nhg_ctx_process_new(24)` → `zebra_nhg_process_grp()`
   - `depends_find_id_add(23)` で 23 の参照数を 0→1 にする
   - 25 はまだ読んでいないので失敗し、`return -1`
3. 呼び出し元が `depends_decrement_free()` → `zebra_nhg_decrement_ref(23)` を呼び、参照数が 1→0 になる
4. `ZEBRA_NHG_CREATED(23)` が真（proto zebra のもの）なので `zebra_nhg_uninstall_kernel(23)`
   → `dplane_nexthop_delete()` で **RTM_DELNEXTHOP id=23 を送る**
5. カーネルは id 23 を消し、グループ 24 は `group 25` だけになる。fd00::2（nhid 23）も消える
6. グループ 24 は後でもう一度処理されるが（requeue）、23 がもう無いので失敗する。
   直後の経路の読み込みでも `id=23` と `id=24` が見つからず、旧経路は zebra の RIB に入らない
7. bgpd のセッションが戻って経路を入れ直すまで、カーネルは片系のまま

### 証拠

ip monitor（kill は 18:03:49。zebra は 18:03:54 に起動）:
```
18:03:54.407754 Deleted id 23 via fe80::...:164e dev eth1 scope link proto zebra
18:03:54.407878 id 24 group 25 proto zebra          ← ECMP グループから eth1 が抜けた
18:04:04.645839 fd00::100 nhid 46 ...               ← bgpd が入れ直して 2 本に戻る（約 10 秒後）
```
zebra のエラーログ（error レベルなので、起動直後でもコンテナのログに出る）:
```
Received Nexthop Group from the kernel with a dependent Nexthop ID (25) which we do not have in our table
Zebra failed to find the nexthop hash entry for id=23 in a route entry
Zebra failed to find the nexthop hash entry for id=24 in a route entry
```
strace（ホストから watchfrr を `-f` で追跡）では、新しい zebra の dplane スレッドが起動 0.3 秒後に
`nlmsg_type=0x69 (RTM_DELNEXTHOP)`、`NHA_ID=0x17 (=23)` を送っているのを確認した。**消しているのは zebra 自身。**

## いつ起きるか（発生条件）

**再起動前のカーネルで、`ip nexthop show` を見て「ECMP グループの ID < メンバーの ID」になっているかどうか**で決まる。
例: `id 24 group 23/25` なら起きる。`id 26 group 21/25` なら起きない。
この予測は、試験した全回で結果と一致した（8.3.1 で起きた回はすべて条件が成立、起きなかった回はすべて不成立）。

なぜグループの ID のほうが小さくなるのか:
- zebra は新しい ECMP グループを作るとき、**グループの ID を先に払い出し**、その後で足りないメンバー（シングルトン）を作る（`zebra_nhe_find()`）
- そのため、2 本目の経路のシングルトンがまだ無い状態で fd00::100（2 本）が先に処理されると、グループ N、メンバー N+1 になる
- これが起きるのは、bgpd が 2 つのピアの UPDATE を同じバッチで処理して、fd00::2 → **fd00::100（2 本）** → fd00::3 の順に zebra へ送ったとき
  （ピアが ~10ms 差で上がったとき）。ピアが 1 秒ずれて上がると、2 本目のピアの経路は fd00::3 → fd00::100 の順で届くので安全

### 閉塞（shut）の有無で変わるか → 変わる

| シナリオ（official 8.3.1） | 条件成立 / 片系 |
|---|---|
| deploy 直後に再起動（shut なし）| 2/8 で成立。成立した回は 2 回とも片系 約 10 秒 |
| 片系を shut → no shut してから再起動 | **0/6**（eth1 3 回、eth2 3 回）。片系なし |
| 毎回 shut → no shut を挟んで 4 回連続で再起動 | **0/4** |
| shut を挟まず 5 回連続で再起動 | **5/5 で成立**。毎回片系（2.2〜5.6 秒）|

- shut → no shut すると、戻ってきたピアの経路で 1 本目の経路（fd00::3）が先に届けばシングルトンが先にでき、グループの ID のほうが大きくなる → 安全な状態になる。
  **ただし追試（2026-12-11、`preserve-fw-state` あり）では、no shut の後でも 4 回中 2 回で `id 59 group 49/60` のようにグループが先にできた。順序は保証されないので、shut → no shut は確実な回避策ではない**
- 逆に、**一度この状態で再起動すると、再起動後も同じ状態になりやすい**（再起動後は 2 つのピアが同じ RA 待ちでほぼ同時に上がるため）。
  試験では、条件が成立した再起動の後は 5/5 で、次の再起動でも条件が成立した。いったん踏むと、再起動のたびに踏み続ける

片系の長さは「zebra の再起動から BGP が戻るまで」。この lab は unnumbered なので、ピアの RA 待ちが大半を占める（約 9 秒）。

## バージョン別の結果

| バージョン | 条件成立の回数 | 片系（zebra が削除） | 旧経路と新経路の二重化 |
|---|---|---|---|
| 8.3.1 official | 多数 | **あり（約 10 秒）** | 時々あり（-K まで残る回もあった）|
| 8.3.1 + `35729f38fa`（自分でビルド）| 7 回 | なし | **7/7 であり（19〜23 秒、-K で解消）** |
| master 2022-08（PR #11777 の直前、`c84545df19`）| 1 回 | なし | あり（11.6 秒）|
| master 2022-08（PR #11777 の merge、`66b974b423`）| 5 回 | なし | なし |
| 8.4.0 official | 4 回 | なし | なし |
| 9.1.3 official | 4 回 | なし | なし |
| 10.5.0 / master（2026-12-10）| 0 回（たまたまタイミングが合わなかった）| なし | なし |

- 「二重化」: 旧経路（nhid 23 など）が zebra の RIB に入らないので、bgpd が入れ直したときに zebra は
  replace ではなく新規追加を送る。IPv6 では、カーネルの中で旧経路と新経路が並んでしまう。旧グループが `-K 30` で掃除されるまで続く
- 自分でビルドしたものは、official 8.3.1 のイメージの zebra バイナリだけを差し替えたもの、
  または Dockerfile（docker/alpine）からイメージを丸ごとビルドしたもの。後者では、
  musl のヘッダ競合を避けるために、`zebra/tc_netlink.c` から `#include <linux/if_ether.h>` を消している（今回の件には関係しない）

## 別件（今回の 10 秒とは別の現象）

- **bgpd が EOR を待たずに経路を入れる**（8.3.1 でも master でも）: 再起動後に先に上がったピアの経路だけで先に FIB に入れ、
  0.2〜1 秒ほど片系になる。`Starting deferred path selection ... #routes 0` が出ていて、選択の待ち合わせが効いていない
  （前回の master での調査を参照）
- master 2022-08 の PR #11777 直前のスナップショットでは、二重化した旧経路が -K を過ぎても残ることがあった（今回の主題とは別）
- 1 回だけ、PR #11777 の merge 版で、条件が成立していないのに 8 秒の片系が出た。8 回試し直したが再現せず、原因は不明
  （ピアの片方が遅れて上がり、上の EOR の件で片系になった可能性が高い）

## 8.3.x のままでの回避策

- **`no zebra nexthop kernel enable` は効かず、むしろ悪化する**: 試したところ、5 回の再起動のすべてで fd00::100 が二重化し、
  最後は 3 本並び、nexthop オブジェクトも 45 個たまった。設定が反映されるのが起動処理の後なので、混ざってしまうと見ている。使わないこと
- 再起動の前に `ip nexthop show` で条件（グループ ID < メンバー ID）を確認する。成立していたら、片系を shut → no shut すると状態が変わることがある
  （最初の試験では 10/10 で避けられたが、追試では no shut の後も 4 回中 2 回で条件が成立した。no shut の後にもう一度確認すること。shut している間は計画的に片系になる）
- 根本対策は 8.4 以降に上げること。8.3 に留まるなら `35729f38fa` と PR #11777 を backport する
  （前者はそのまま当たる。PR #11777 は MetaQ の enum の整理などに依存していて衝突するので、手で直す必要がある）

## 試験に使ったもの

スクリプトと生データは、スクラッチパッド `/tmp/claude-0/s/396359240485/scratchpad/` にある（再起動などで消える可能性あり）。
- `trial3.sh`: lab を作り直し →（任意で片系を shut → no shut）→ r1 を再起動。0.2 秒ごとの経路、ip monitor、デバッグログ、コンテナのログ、予測を記録
- `consec.sh`: 1 回 deploy して N 回連続で再起動
- `strace831.sh`: ホストの strace で、新しい zebra の netlink 送受信を記録
- 結果のまとめ: `t831-summary.txt`（shut 別）、`tb-summary.txt` / `tc-summary.txt`（自分でビルドしたもの）、`tv-summary.txt`（各バージョン）、`cs-summary.txt`（連続再起動）
- ビルドしたイメージ: `local/frr:8.3.1`、`local/frr:8.3.1-nhgtimer`、`local/frr:pr11777-pre`、`local/frr:pr11777-post`
