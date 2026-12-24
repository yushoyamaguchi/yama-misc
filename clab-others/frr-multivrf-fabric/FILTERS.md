# 経路フィルタの整理

略記: fc1 = az-c fabric 1-conv / fa1 = az-a fabric 1-conv / fa2 = az-a fabric 2or3 (az-b も同じ) /
top1 = top-router 1-conv / top2 = top-router 2or3 / ext = 外部

AS: fabric は全部 65000 (横は iBGP) / top は全部 65500 / ext・vRT は別々。すべてプライベート。

コミュニティ (fabric で付与):
- `65000:<az><vrf>` … vRT が originate した経路 (a=1, b=2, c=3。例: az-a の VRF2 = `65000:12`, vc1 = `65000:31`)
- `65000:100<vrf>` … top<vrf> から受けた経路

---

## 1. 絶対必要なフィルタ 3 つ

根っこにある問題: fabric が全部同じ AS で横が iBGP、さらに top へ remove-private-as で出す。
このため fabric を出た経路はどこから来ても AS_PATH が `65000` だけになり、
**AS_PATH によるループ防止も VRF の区別も効かない**。だからコミュニティで区別するしかない。

### A. fc1 → fa1 / fb1 (横の iBGP): VRF1 の経路だけ通す
| | |
|---|---|
| 入れる場所 | fc1 の iBGP neighbor の out (`TO-PEER`: `65000:1001` / `:11` / `:21` / `:31` だけ許可) |
| 防ぐ経路の流れ | fc1 が top2/3 から受けた VRF2/3 の経路 (ext2/3 の default 以外の経路、a/b の VRF2/3 vRT 経路) が fa1/fb1 に入る |
| 防ぐ通信の流れ | az-a/b の VRF1 から VRF2/3 宛の通信が fa1 → fc1 → top2/3 と出ていく (**片道だけ漏れる**。戻りの経路が無いので通信は成立しないが、パケットは外に出ていく) |
| 検証 | 外すと fa1 に `100.2.0.0/24 via fc1` が入った |
| 補足 | VRF をまたぐ経路が集まるのは fc1 だけなので、必須なのは fc1 だけ。fa/fb 同士の横には元々同じ VRF の経路しか無い |

### B. fabric → top: 自 AZ の vRT 経路だけ通す (iBGP で受けた経路を出さない)
| | |
|---|---|
| 入れる場所 | 全 fabric の top neighbor の out (`TO-TOP`: 自分の `65000:<az><vrf>` だけ許可) |
| 防ぐ経路の流れ ① | 他 AZ の vRT 経路 (横の iBGP で受けたもの) を top に出す。remove-private-as で本物と同じ `65000` になる |
| 防ぐ通信の流れ ① | top が「本物の AZ 直接」と「別 AZ 経由」で ECMP を組み、半分が横のリンクを迂回する |
| 防ぐ経路の流れ ② (fc1) | fc1 が iBGP で受けた a/b の **VRF1** の vRT 経路を top2/top3 に出す |
| 防ぐ通信の流れ ② (fc1) | ext2/3 (VRF2/3) から az-a/b の VRF1 の vRT へ、fc1 経由で届いてしまう (**VRF 漏れ**) |
| 検証 | ① fa1 で外すと top1 で `10.1.2.0/24` が fb1 直接と fa1 経由の ECMP になった。② fc1→top2 で外すと top2 と ext2 に `10.1.1.0/24` (az-a の VRF1) が入った |

### C. fabric → top: top から受けた経路を top に返さない (FRR の実装に助けられた分)
| | |
|---|---|
| 入れる場所 | B と同じ `TO-TOP` (ホワイトリストなので B を入れれば一緒に止まる)。もっと堅くするなら top の in で `65000:100x` を拒否する |
| 防ぐ経路の流れ | fabric が top から受けた ext の default と詳細経路を top に返す。remove-private-as で `65500`/`64601` が消えると `65000` だけになる |
| 防ぐ通信の流れ | ① top1 の本物の経路は prepend で長い (`64601 64601 64601`)。それより `65000` 1 個の方が短いので、top1 は fabric から返ってきた経路を選ぶ。その fabric は top1 へ向けているので **top1↔fabric でループ**する。② fc1 は ext2/3 の経路を top1 に返す。そうすると top1 → fa1 などに VRF2/3 の経路が配られ、**VRF1 から VRF2/3 へ漏れる** |
| FRR で起きなかった理由 | FRR の remove-private-AS は、送り先の AS (65500) がパスに入っていると消さない (`all` でも同じ)。そのため top 側で `as-path contains our own AS` として捨てられた (debug で確認) |
| 注意 | 本番機器の remove-private-as が同じ動きとは限らない。**B のホワイトリストは必ず入れておく** |

---

## 2. 5 × 5 表 (経路の出どころ × その経路を扱う機器)

各マスの列の意味:
- **本来の扱い (from → to)**: その機器がどこから受け、どこへ出すべきか
- **ここで必要なフィルタ等**: その機器に入れる設定
- **防げないので相手側で使わないでもらう**: フィルタを入れても相手に出てしまうもの。受け取った側が AS loop で捨てる、または経路の優先度で使わない、のどちらかで処理してもらう

### 経路1: vRT az-c 1-conv (vc1 `10.1.3.0/24`, `65000:31`)
| 扱う機器 | 本来の扱い (from → to) | ここで必要なフィルタ等 | 防げないので相手側で使わないでもらう |
|---|---|---|---|
| fc1 | vc1 → top1/2/3 全部、fa1/fb1 (iBGP)。vc1 には返さない | in: `31` を付ける。out top: `31` を許可 (B)。out vRT: default だけ | top1/2/3 から自分の経路が返ってくる (allowas-in のため受け取る)。fc1 自身が、AS_PATH が長いほうなので使わない |
| fa1 | fc1 (iBGP) から受ける → どこにも出さない (top1 には fc1 自身が出す) | out top: B で止める。out vRT: default だけ | top1 から返ってくる `65500 65000`。fa1 が AS loop で捨てる |
| fa2 | 持たない (default で top2 に送り、そこから届く) | なし (横のつながりが無いので入ってこない) | top2 から `65500 65000` が来る。fa2 が AS loop で捨てる (a/b に allowas-in を入れてはいけない) |
| top1 | fc1 → ext1、fa1/fb1、fc1 (配るのは全部) | なし (fa1/fb1 から重複して来ないのは、fa1/fb1 側の B のおかげ) | fa1/fb1 は AS loop で捨てる。fc1 は使わない (上と同じ) |
| top2 | fc1 → ext2、fa2/fb2、fc1 | なし | fa2/fb2 は AS loop で捨てる。fc1 は使わない |

### 経路2: vRT az-a 1-conv (va1 `10.1.1.0/24`, `65000:11`)
| 扱う機器 | 本来の扱い (from → to) | ここで必要なフィルタ等 | 防げないので相手側で使わないでもらう |
|---|---|---|---|
| fc1 | fa1 (iBGP) から受ける → どこにも出さない。特に top2/3 に出してはいけない | out top: B で止める (止めないと VRF 漏れ②)。out vRT: default だけ | top1 経由でも `65500 65000` が来る (allowas-in のため受け取る)。iBGP で受けたほうが短いので、こちらは予備になる |
| fa1 | va1 → top1、fb1/fc1 (iBGP)。va1 には返さない | in: `11` を付ける。out top: `11` を許可。out iBGP: VRF1 を許可。out vRT: default だけ | top1 から返ってくる。fa1 が AS loop で捨てる |
| fa2 | 持たない | なし (入る経路が無い) | なし |
| top1 | fa1 だけから受ける → ext1、fb1、fc1 | なし (fb1/fc1 から重複して来ないのは、fb1/fc1 側の B のおかげ) | fb1 は AS loop で捨てる。fc1 は予備として持つ (上と同じ) |
| top2 | 持たない | なし (fc1 側の B のおかげ) | なし |

### 経路3: vRT az-a 2or3 (va2 `10.2.1.0/24`, `65000:12`)
| 扱う機器 | 本来の扱い (from → to) | ここで必要なフィルタ等 | 防げないので相手側で使わないでもらう |
|---|---|---|---|
| fc1 | top2 から受ける (allowas-in がある理由はこれ) → どこにも出さない | `allowas-in 1`。in: `1002` を付ける。out iBGP: A で止める。out top1/3: B で止める。out top2: B/C で止める。out vRT: default だけ | なし |
| fa1 | 持たない | なし (fc1 側の A のおかげ) | なし |
| fa2 | va2 → top2、fb2 (iBGP)。va2 には返さない | in: `12` を付ける。out top: `12` を許可。out iBGP: VRF2 を許可。out vRT: default だけ | top2 から返ってくる。fa2 が AS loop で捨てる |
| top2 | fa2 だけから受ける → ext2、fb2、fc1 | なし (fb2 から重複して来ないのは、fb2 側の B のおかげ) | fb2 は AS loop で捨てる。fc1 は**受け取って使う** (これが本来の用途) |
| top1 | 持たない | なし (fc1 側の B のおかげ) | なし |

### 経路4: 外部 1-conv (ext1 default と `100.1.x`、fabric で `65000:1001` を付ける)
| 扱う機器 | 本来の扱い (from → to) | ここで必要なフィルタ等 | 防げないので相手側で使わないでもらう |
|---|---|---|---|
| fc1 | top1 → vc1 (default だけ)、fa1/fb1 (iBGP)。top には返さない | in: `1001` を付ける。out top: C で止める。out vRT: default だけ | default が top1/2/3 から 3 本来て ECMP になる。詳細経路で抜けるという前提で許容する |
| fa1 | top1 → va1 (default だけ)、fb1/fc1 (iBGP)。top1 には返さない | in: `1001` を付ける。out top: C で止める。out vRT: default だけ | fb1/fc1 から iBGP でも同じ経路が来る。eBGP のほうが優先されるので予備になる |
| fa2 | 持たない | なし (fc1 側の C のおかげ。FRR では top の AS loop 検知でも止まる) | なし |
| top1 | ext1 → fa1、fb1、fc1 | なし (本番機器で堅くするなら、in で `65000:100x` を拒否する) | ext1 に返ったものは ext1 が AS loop で捨てる |
| top2 | 持たない | なし (fc1 側の C のおかげ) | なし |

### 経路5: 外部 2or3 (ext2 default と `100.2.x`、fabric で `65000:1002` を付ける)
| 扱う機器 | 本来の扱い (from → to) | ここで必要なフィルタ等 | 防げないので相手側で使わないでもらう |
|---|---|---|---|
| fc1 | top2 → vc1 (default だけ)。fa1/fb1 にも top1/3 にも出さない | in: `1002` を付ける。out iBGP: A で止める。out top: C で止める。out vRT: default だけ | default が 3 本来る (経路4 と同じ) |
| fa1 | 持たない | なし (fc1 側の A と C のおかげ) | なし |
| fa2 | top2 → va2 (default だけ)、fb2 (iBGP)。top2 には返さない | in: `1002` を付ける。out top: C で止める。out vRT: default だけ | fb2 から iBGP でも来る。予備になる |
| top2 | ext2 → fa2、fb2、fc1 | なし (堅くするなら経路4 と同じ) | ext2 に返ったものは ext2 が AS loop で捨てる |
| top1 | 持たない | なし (fc1 側の C のおかげ) | なし |

---

## 3. 相手側で使わないでもらう前提のまとめ
1. **top は受けた経路を全部、fabric に返してくる。**
   - fa/fb は自分の AS (65000) を見つけて AS loop で捨てる。そのため **a/b に allowas-in を入れてはいけない**。
   - fc1 は allowas-in のため受け取ってしまう。自分が直接持っている経路 (vRT から直接、または iBGP) のほうが AS_PATH が短いので、返ってきた経路は使われない。
2. **fc1 は default を 3 VRF 分受け取る。** どの詳細経路にも当たらない vc1 の通信は、3 つの VRF に振り分けられる。全部詳細経路で抜けるという前提で許容する。
3. **C は FRR の動きに頼らない。** 本番機器では、B のホワイトリスト (必要なら top の in フィルタも) で確実に止める。
