# frr831-bgp-ecmp

`../frr-bgp-ecmp` と同じ構成を FRR 8.3.1 で動かすもの。

FRR + eBGP (IPv6 only, リンクに fd12::/64・fd13::/64 を振って numbered で peer) で ECMP を確認する 3 ノード構成。Graceful Restart 有効。

```
            eth1 ---- eth1  r2 (AS65002, lo fd00::2, 広告は anycast fd00::100 のみ)
 r1 (AS65001)
 lo fd00::1  eth2 ---- eth1  r3 (AS65003, lo fd00::3, 広告は anycast fd00::100 のみ)
```

- r2 / r3 が同じ `fd00::100/128` を広告し、r1 に nexthop 2 本の ECMP ルートが入る
- r2 / r3 が広告するのは `fd00::100/128` だけ（tb7/tb9 で default 経路 1 本だけを受けているのに合わせている）。lo の fd00::2 / fd00::3 も広告すると、同じ nexthop を 1 本だけで使う経路が ECMP の前後に入り、nexthop ID の並びが毎回「混在」になってしまう
- AS が違うので r1 に `bgp bestpath as-path multipath-relax` が必要
- r1 は `net.ipv6.fib_multipath_hash_policy=1`（L4 ハッシュ）にしてあるので、ポートでパスが分かれる
- 全ノード `bgp graceful-restart`

## 起動 / 削除

```sh
./deploy.sh
./destroy.sh
```

## 確認

```sh
R1="sudo docker exec clab-frr831-bgp-ecmp-r1"

# BGP セッション
$R1 vtysh -c 'show bgp ipv6 unicast summary'

# ECMP ルート (nexthop が eth1 / eth2 の 2 本)
$R1 vtysh -c 'show ipv6 route fd00::100/128'
$R1 ip -6 route show fd00::100

# 送信元ポートごとにどちらのパスが選ばれるか
for p in $(seq 1000 1009); do
  $R1 ip -6 route get fd00::100 from fd00::1 ipproto tcp sport $p dport 80 | head -1
done

# 疎通
$R1 ping -c 2 -I fd00::1 fd00::100
```

## Graceful Restart の確認

```sh
$R1 vtysh -c 'show bgp neighbors graceful-restart'

# r2 の bgpd を落とす -> r1 は r2 経由の経路を (stale) で保持し、FIB の ECMP も維持
sudo docker exec clab-frr831-bgp-ecmp-r2 sh -c 'kill -9 $(pidof bgpd)'
$R1 vtysh -c 'show bgp ipv6 unicast fd00::100/128'   # 65002, (stale)
$R1 ip -6 route show fd00::100                        # nexthop 2 本のまま
# watchfrr が bgpd を再起動 -> セッション再確立で stale が解除される
```
