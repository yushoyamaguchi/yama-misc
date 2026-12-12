# FRR 8.3.x: `zebra -r` での再起動直後に ECMP が片系になる仕組み

この文書は、次の 3 つを FRR のコード、検証環境（tb7）のログと `ip monitor`、lab の結果の 3 方向から説明する。

- `zebra -r`（再起動時にカーネルの経路を残す）で FRR を再起動した直後に、BGP の ECMP が片系になる仕組み
- それが起きる条件
- 8.4 で直っている理由

コードの行番号は、断りがなければ `frr-8.3.1` タグの `zebra/zebra_nhg.c`。

---

## 1. 結論

- **原因は zebra のバグ。** 再起動直後の zebra は、カーネルにある nexthop を ID の小さい順に読み込む。グループを読んだ時点でメンバーがまだ読まれていないと、グループの読み込みは失敗する。その後始末で、**すでに読み込んでいた別のメンバーの nexthop をカーネルから消してしまう**。カーネルはそのメンバーをグループから外すので、ECMP が片系になる。
- **起きる条件**：1 つの ECMP グループに、**グループより ID が小さいメンバーと大きいメンバーが混ざっている**こと（例：189 < 194 < 195）。片方の経路が先に 1 本で入り、後からもう片方が加わると、この並びになる。代表的な場面は次の 2 つ。
  - 片系ずつ shut → no shut したとき
  - 再起動中に BGP の nexthop の到達確認がわずかに遅れたとき
- **その後遺症**：zebra がカーネルの経路を把握できない。そのため、BGP が経路を入れ直すときに **default が 2 本重複**し、片系の経路の方が残ることがある（tb7 では今も残っている）。
- **直したコミット**：`35729f38fa`「zebra: Add a timer to nexthop group deletion」（8.4.0 から）。参照が 0 になった nexthop を、すぐに消さず 180 秒残すようにした。本来の目的は性能改善（使い回し）で、**今回のバグは副作用として直っている**。読み込み順の問題そのものは 8.4 でも残っている。
- **8.3.x のまま防ぐ方法**：隠しコマンド `no zebra nexthop kernel enable` は lab で試したが、**かえって悪化した**（6 章）。

---

## 2. 前提：nexthop ID と nexthop グループ

### 2.1 カーネルの nexthop オブジェクト

Linux 5.3 以降、経路の行き先（nexthop）を経路とは別のオブジェクトとして登録できる。

```
id 189 via fe80::…b0a9 dev ens17f1v1            ← 単一の nexthop
id 195 via fe80::…aa92 dev ens17f0v1            ← 単一の nexthop
id 194 group 189/195                             ← ECMP グループ（メンバーを ID で参照）
default nhid 194 proto bgp metric 20 …           ← 経路はグループの ID を指すだけ
```

- `ip nexthop show` で一覧を、`ip -6 route` の `nhid N` で経路がどれを使っているかを見られる。
- **メンバーの nexthop を消すと、カーネルはそのメンバーを全グループから外し、そのメンバーを直接使っている経路を消す。** グループのメンバーが空になれば、グループも消える。

### 2.2 zebra 側の nexthop（nhe）

- zebra は nexthop を nhe（nexthop hash entry）として持つ。同じ中身の nhe は使い回す。
- nhe ごとに参照数（refcnt）を数え、0 になるとカーネルから消す（`RTM_DELNEXTHOP`）。
- 8.3.1 の該当コード：

```c
// zebra_nhg.c:1629-1643  zebra_nhg_decrement_ref()
	nhe->refcnt--;
	...
	if (ZEBRA_NHG_CREATED(nhe) && nhe->refcnt <= 0)
		zebra_nhg_uninstall_kernel(nhe);      // ← 参照 0 で即カーネルから削除
```

### 2.3 ID の振り方：グループが先、新しいメンバーが後

zebra は ECMP グループを作るとき、**グループ自身の ID を先に取り**、その後でメンバーを探す。メンバーが無ければ、そこで新しく作る。

```c
// zebra_nhg.c:720-721  zebra_nhe_find()
	if (lookup->id == 0)
		lookup->id = nhg_get_next_id();       // ← グループの ID をここで確保
...
// zebra_nhg.c:790-798
		for (nh = newnhe->nhg.nexthop; nh; nh = nh->next) {
			...
			depends_find_add(&newnhe->nhg_depends, nh, afi,   // ← メンバーは後で探す（無ければ作る）
					 newnhe->type, from_dplane);
		}
```

tb7 のログでも、グループ 216 を取った後でメンバー 217、218 が作られている。

```
28.674371 nhg_get_next_id: ID 216 checking
28.674381 zebra_nhe_find: => created … (216)
28.674426 nhg_get_next_id: ID 217 checking          ← メンバー 1
28.674543 nhg_get_next_id: ID 218 checking          ← メンバー 2
```

つまり、メンバーのうち**前から有った nexthop はグループより ID が小さく、このとき新しく作った nexthop はグループより ID が大きい**。

### 2.4 起動時の読み込み：ID の小さい順に 1 つずつ

- `zebra -r` で起動すると、zebra は最初にカーネルの nexthop をすべて読み込む。
- カーネルは nexthop を ID 順に保持しており、**ID の小さい順**に返す。
- zebra は起動中、読んだ nexthop をその場で 1 つずつ処理する（`zebra_nhg_kernel_find()` の `if (startup) return nhg_ctx_process(ctx);`、1328 行付近）。
- そのため、**グループを処理する時点で、それより ID の大きいメンバーはまだ読まれていない。**

---

## 3. 仕組み（8.3.1 のコード）

グループを読んだときの処理は `nhg_ctx_process_new()`（1147 行〜）。

```c
// zebra_nhg.c:1174-1181
	if (nhg_ctx_get_count(ctx)) {
		nhg = nexthop_group_new();
		if (zebra_nhg_process_grp(nhg, &nhg_depends,
					  nhg_ctx_get_grp(ctx), count)) {
			depends_decrement_free(&nhg_depends);    // ← ③ 失敗時の後始末
			nexthop_group_delete(&nhg);
			return -ENOENT;
		}
```

メンバーを先頭から順に探すのが `zebra_nhg_process_grp()`（623 行〜）。

```c
// zebra_nhg.c:629-645
	for (int i = 0; i < count; i++) {
		depend = depends_find_id_add(depends, grp[i].id);  // ← ① 見つかれば確保（参照 +1）
		if (!depend) {
			flog_err(EC_ZEBRA_NHG_SYNC,
				 "Received Nexthop Group from the kernel with a dependent Nexthop ID (%u) which we do not have in our table",
				 grp[i].id);
			return -1;                                  // ← ② 未読のメンバーで失敗
		}
		...
	}
```

後始末で、確保した分の参照を戻す。

```c
// zebra_nhg.c:1474-1478
static void depends_decrement_free(struct nhg_connected_tree_head *head)
{
	nhg_connected_tree_decrement_ref(head);   // ← ④ 確保したメンバーの参照 -1 → 0
	nhg_connected_tree_free(head);
}
```

参照が 0 になると、2.2 の `zebra_nhg_decrement_ref()` から `zebra_nhg_uninstall_kernel()` が呼ばれ、**⑤ そのメンバーの nexthop がカーネルから消される**。

tb7 の値（189 / 194 = group 189/195 / 195）で追うと次のようになる。

| 順 | 読むもの | 何が起きるか |
|---|---|---|
| 1 | 189（b0a9）| 登録（参照 0）|
| 2 | 194（group 189/195）| ① 189 は見つかり、参照 0→1 で確保 → ② 195 は未読なので失敗 → ④ 189 の参照 1→0 → ⑤ **`RTM_DELNEXTHOP 189`** |
| 3 | 195（aa92）| 普通に登録。確保されていなかったので無傷 |
| カーネル | | 189 をグループ 194 から外す → **194 = aa92 だけ → 片系** |

**片方の線だけが消える理由**は、経路の中身ではなく ID の大小にある。グループより ID が小さいメンバーは先に読まれて確保されるので、失敗の後始末で消される。大きいメンバーはまだ読まれていないので、巻き込まれない。

---

## 4. 発生する条件

### 4.1 グループとメンバーの ID の関係で 3 通り

| メンバーとグループの ID | 起動時の結果 | 実例 |
|---|---|---|
| **小さいものと大きいものが混在**（小 < グループ < 大）| 小さい方が消され、**片系** | tb7：189 < 194 < 195。8.3.1 lab：39 < 43 < 44（numbered 化した lab での再現）|
| 全メンバーがグループより小さい | 正常に読み込まれる。何も起きない | lab（ctl）：21, 28 < 29。下の 4.3 |
| 全メンバーがグループより大きい | 最初のメンバーで失敗するが、何も確保していないので**削除は起きない**。ただしグループと経路は zebra に取り込まれない（5 章の重複の原因になり得る）| lab（ctl2）：47 < 48, 49。下の 4.3 |

### 4.2 混在の並びができる場面

2.3 の振り方から、「**片方の経路が先に 1 本だけで入り、後でもう片方が加わる**」と必ず混在の並びになる。

| 場面 | 例 |
|---|---|
| 片系ずつ shut → no shut | tb7 の 23:08:35 shut → 23:09:00 no shut で、189（shut しなかった側の既存の nexthop）< 194 < 195（no shut した側を新規作成）|
| 再起動中に BGP の nexthop 到達確認が間に合わない | tb7 の 23:09:28：b0a9 だけが 0.05 秒先に入り 215 を作成 → その後 219 = group 215/220 → **215 < 219 < 220**。shut していなくても、次の再起動で片系になる並びが既にできている |
| lab の初回起動 | ctl lab の起動直後：21 < 22（group 21/23）< 23 |

逆に、**メンバーになる nexthop が他の経路のためにずっと存在していれば**、グループは後から作られるので「全メンバーがグループより小さい」になる。lab では相手のループバック（fd00::2、fd00::3）が各線の単一 nexthop を使っているため、こうなりやすい。tb7 は default 経路しか受けていないので、こうならない。

### 4.3 lab での確認（2026-12-11、8.3.1、shut → no shut → 再起動）

ctl：その場で用意した 8.3.1 lab のコピーに、shut → no shut → 再起動をした結果。

```
== 再起動前
id 21 via …b5b1 dev eth2
id 28 via …c57e dev eth1        ← no shut で作り直されたが、fd00::2 のために先に作られていた
id 29 group 21/28               ← 全メンバー < グループ
== 再起動後：削除なし。ECMP のまま 29 → 47 に置き換わっただけ
```

ctl2：続けて、もう一度再起動した結果（再起動前は 47 < 48, 49 で、全メンバーがグループより大きい）。

```
docker logs: Received Nexthop Group from the kernel with a dependent Nexthop ID (48) which we do not have in our table
             Zebra failed to find the nexthop hash entry for id=47 in a route entry
ip monitor:  19:09:36.139 fd00::100 nhid 67 …（ECMP）を追加    ← 取り込めなかった nhid 47 の経路の横に重複
             19:10:03.149 Deleted fd00::100 nhid 47 …          ← 27 秒後の -K 30 の掃除で 47 が消えて重複解消
```

削除（片系）は起きず、重複した 2 本もどちらも ECMP だったので通信への影響はない。

---

## 5. tb7 での証拠（2026-12-11、JST）

### 5.1 時系列

| 時刻 | 出来事 | カーネルの default |
|---|---|---|
| 〜23:08:35 | 前回の再起動の残骸 | nhid 184（aa92 単一）と nhid 188（ECMP）の 2 本 |
| 23:08:35.655 | 1a1a::1 を shut | nhid 189（b0a9） |
| 23:09:00.163 | no shut | nhid 194 = group 189/195（**混在の並び**）|
| 23:09:23 | `systemctl restart tripleo_frr` | |
| 23:09:23.158 | zebra が 189 を削除 | 194 = aa92 だけ（**片系 約 5.5 秒**）|
| 23:09:28.635 | BGP が b0a9 だけで経路を入れる | 194（aa92）と 215（b0a9）の 2 本 |
| 23:09:28.685 | aa92 も解決して ECMP にする | **215（b0a9）と 219（ECMP）の 2 本**。23:36 時点でも残存 |

### 5.2 no shut で混在の並びができる

```
23:09:00.162 _netlink_nexthop_build_group: ID (194): group 189/195
ip monitor:  [NEXTHOP]id 195 via …aa92 …  →  [NEXTHOP]id 194 group 189/195
```

### 5.3 再起動で 189 が消される

debug ログは bgpd の起動（23:09:23.398）からしか無く、zebra の起動時読み込みは debug の設定が効く前なので残らない。`ip monitor` に結果が出ている。

```
[23:09:23.158545] [NEXTHOP]Deleted id 189 via fe80::…b0a9 dev ens17f1v1 …   ← 3 章の ⑤
[23:09:23.158620] [NEXTHOP]id 194 group 195                                    ← カーネルが 189 を外した
```

エラー出力（コンテナのログ）には、次の行が出ているはず（lab では同じ行を確認済み）。

```
Received Nexthop Group from the kernel with a dependent Nexthop ID (195) which we do not have in our table
Zebra failed to find the nexthop hash entry for id=194 in a route entry
```

### 5.4 BGP の 0.05 秒（nexthop 到達確認の競合）

```
28.623176 bgp_update(0.0.0.0): NH unresolved          ← aa92 の経路を受信。まだ未解決
28.623213 EOR REQ 2, EOR RCV 2                        ← 待ちが終わって経路を選ぶ
28.623302   nhop [1]: fe80::…b0a9 (count 1)           ← b0a9 だけで zebra へ
28.623787 NH update for fe80::…aa92 … Valid           ← 0.5 ms 後に解決
28.673937 Tx route add … count 2                      ← 2 本で送り直し
```

### 5.5 default が重複する仕組み

1. グループ 194 を取り込めなかったので、zebra はカーネルの default（nhid 194）を知らない。
   ```
   28.623932 rib_add_multipath_nhe: … ::/0 … existing 0x0
   ```
2. そのため、置き換えではなく新規追加で送る。カーネルは 194 の横に 215 を別の経路として追加する。
   ```
   [23:09:28.635528] [ROUTE]default nhid 215 via …b0a9 …
   ```
3. 215 → 219 への更新では、zebra は nhid を付けずに削除を送る。中身は DST と PRIORITY だけ（23:08:35.665 のダンプで同じ形を確認できる）。
   ```
   nlmsghdr [… type=(25) DELROUTE …]
     rta [… type=(1) DST]  ::
     rta [… type=(6) PRIORITY]  20
   ```
   カーネルは**最初に一致した古い 194 を消す**。消してほしかったのは 215。
   ```
   [23:09:28.685484] [ROUTE]Deleted default nhid 194 …
   [23:09:28.685518] [ROUTE]default nhid 219 …（ECMP）
   ```
4. zebra は「215 を 219 に置き換えた」つもりなので、215 の経路は管理外のまま残る。
   ```
   default nhid 215 via fe80::…b0a9 dev ens17f1v1 …       ← 23:36:20 時点でも残っている
   default nhid 219 … nexthop via …b0a9 / via …aa92
   ```

- IPv6 では、metric が同じ経路が 2 本あっても、それらをまとめて ECMP にはしない。通常は先に入った方（215、単一）が使われる。そのため、**見た目は ECMP でも実際は片系になっている可能性が高い**（`ip -6 route get <宛先>` を宛先を変えて何回か実行し、nhid を確認すること）。
- 再起動前に有った 184 + 188 の 2 本も、前回の再起動で同じ形にできた残骸。23:08:35 の shut で zebra が 184 の nexthop を消したので、一緒に消えた。

---

## 6. 修正コミット

### 6.1 `35729f38fa` zebra: Add a timer to nexthop group deletion（PR #11417、8.4.0 から）

コミットの目的は、不要になった nexthop をすぐ消さずに少し残し、後で同じ中身が必要になったら使い回すこと（zebra とカーネルのやりとりを減らす）。

```c
// frr-8.4 zebra_nhg.c:1689-  zebra_nhg_decrement_ref()
	nhe->refcnt--;

	if (!zebra_router_in_shutdown() && nhe->refcnt <= 0 &&
	    CHECK_FLAG(nhe->flags, NEXTHOP_GROUP_INSTALLED) &&
	    !CHECK_FLAG(nhe->flags, NEXTHOP_GROUP_KEEP_AROUND)) {
		nhe->refcnt = 1;
		SET_FLAG(nhe->flags, NEXTHOP_GROUP_KEEP_AROUND);
		thread_add_timer(zrouter.master, zebra_nhg_timer, nhe,
				 zrouter.nhg_keep, &nhe->timer);    // 既定 180 秒
		return;                                         // ← 消さずに戻る
	}
	...
	if (ZEBRA_NHG_CREATED(nhe) && nhe->refcnt <= 0)
		zebra_nhg_uninstall_kernel(nhe);
```

```c
// frr-8.4 zebra_nhg.c:1714-  zebra_nhg_increment_ref()
	nhe->refcnt++;
	if (thread_is_scheduled(nhe->timer)) {      // 残している最中に使われたら
		THREAD_OFF(nhe->timer);                  // タイマーを止めて
		nhe->refcnt--;
		UNSET_FLAG(nhe->flags, NEXTHOP_GROUP_KEEP_AROUND);   // 普通の状態に戻す
	}
```

**今回のバグに効く理由**

- カーネルから読んだ nexthop には、読み込み時に `NEXTHOP_GROUP_INSTALLED` が付く（8.4 の `nhg_ctx_process_new()` の末尾 `SET_FLAG(nhe->flags, NEXTHOP_GROUP_INSTALLED);`）。
- 3 章の ④ で 189 の参照が 0 になっても、上の条件に当たって 180 秒のタイマーに回る。⑤ の削除まで行かないので、カーネルのグループ 194 は 189/195 のまま、**ECMP が保たれる**。
- 数秒後に BGP が b0a9 の経路を送ると、zebra は同じ中身の nhe を探して 189 を見つける。参照を足すとタイマーが止まり、189 は BGP の経路のものになる。
- 「同じ中身なら使い回す」動きは、8.3.1 の tb7 ログでも確認できる（215 の再利用）。
  ```
  28.684969 zebra_nhe_find: lookup => 0x55a614092d20 (215)
  28.685022 zebra_nhg_increment_ref: nhe 0x55a614092d20 (215) 1 => 2
  ```
  8.3.1 では、ここで探すべき 189 がもう消えているため、`lookup => 0x0` から新しい 214/215 を作っている（28.623882、28.634121）。

**このコミットの限界**

- 読み込み順の問題そのものは直っていない。8.4 でもグループ 194 の取り込みは失敗し、同じエラーも出る（8.4 のコード 640 行に同じメッセージがある）。
- 180 秒以内に BGP が戻らなければ、同じ削除が起きる。`zebra nexthop-group keep` で短くした場合も同じ。

### 6.2 `d7ac4c4d88` zebra: Introduce early route processing on the MetaQ（PR #11777、8.4.0 から）

- 起動時に読んだカーネルの経路を、nexthop の処理より後に処理するよう順番を揃える修正。
- これで 5.5 の重複が防がれる、というのはこれまでの調査での結論（8.4 の lab では、条件がそろっても削除も重複も起きなかった）。この文書ではコードの追い直しはしていない。

### 6.3 関連コミット

| コミット | 内容 | 最初に入った版 |
|---|---|---|
| `c9af62e314` | `zebra nexthop-group keep (1-3600)` を追加 | 8.4 |
| `34a67a7d1e` | `35729f38fa` の後始末 | 8.4 |
| `69906fdbd6` | `d7ac4c4d88` が原因の assert を修正 | 9.1 |
| `2a13b47185` | `35729f38fa` の副作用（残している間にインターフェースが消えると経路が入らない）を修正 | 10.1 |

8.3 系のブランチ（8.3.2 まで）には、どれもバックポートされていない。

---

## 7. 8.3.x のままでの回避策

### 7.1 `no zebra nexthop kernel enable`：使えない（lab で悪化を確認）

- 狙い：zebra がカーネルの nexthop を使わず、経路の中に nexthop を直接書く方式にすれば、ID の問題が無くなる。
- 試したこと：8.3.1 lab の r1 の設定に入れて起動し、shut → no shut → 再起動。
- 結果：
  - 再起動前は nhid 無しの ECMP 経路になっていた（狙い通り）。
  - 再起動直後、設定が効く前の zebra が nhid 付きの経路（nhid 30）を入れ直し、nhid 無しの経路と混在した。
  - その後の削除と追加が食い違い（`File exists`）、**最終的にカーネルは eth1 だけの片系のまま、zebra は ECMP を入れたつもり**になった。
  ```
  zebra: fd00::100 … nexthop_num == 2 … ACTIVE FIB（2 本とも）
  kernel: fd00::100 via fe80::…ce12 dev eth1 proto bgp metric 20   ← 1 本だけ
  ```

### 7.2 その他の案（未検証）

- 各線の単一 nexthop を、他の経路（例：相手のアドレス宛ての経路）で常に使われている状態にしておく。4.2 の理屈では、グループが常に後から作られて「全メンバーがグループより小さい」になる。ただし、相手の link-local アドレスに依存するなど運用上の負担が大きい。
- 8.4 以降に上げる（RHOSP のマイナーアップデートでは 8.3.x のままなので、現状は不可）。

---

## 8. 確認に使うコマンド

```sh
# nexthop の ID とグループの並び（混在なら次の再起動で片系になる）
ip nexthop show
ip -6 route show default

# 再起動時の動きを残す（zebra の起動時読み込みは debug ログに出ないため必須）
ip -ts monitor all

# 起動時の読み込み失敗（debug 不要、エラーとして出る）
podman logs <frr のコンテナ> 2>&1 | grep -E 'dependent Nexthop ID|failed to find the nexthop hash entry'

# 実際にどちらの経路が使われているか（宛先を変えて何回か）
ip -6 route get 2001:db8::1
```
