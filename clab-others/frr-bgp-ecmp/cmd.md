# r1 から r2 との BGP peer を操作するコマンド

r1 の中で実行する前提。r2 は r1 から見て `neighbor fd12::2`、自分の AS は 65001。

```sh
sudo docker exec -it clab-frr-bgp-ecmp-r1 bash
```

## shutdown

```sh
vtysh -c 'conf t' -c 'router bgp 65001' -c 'neighbor fd12::2 shutdown'
```

## no shutdown

```sh
vtysh -c 'conf t' -c 'router bgp 65001' -c 'no neighbor fd12::2 shutdown'
```

## restart（bgpd デーモンの再起動）

bgpd を kill すると、常駐している watchfrr が検知して自動で起動し直す。

```sh
kill -9 $(pidof bgpd)

# 戻ったか確認（pid が変わっていれば再起動済み）
pidof bgpd
vtysh -c 'show watchfrr'
```

- `-9` でいきなり落とすと NOTIFICATION が送られないので、r2 側は Graceful Restart の helper として動き、r1 からの経路を stale で保持する。
- `frrinit.sh restart` や watchfrr の kill はやらない。このコンテナでは watchfrr がメインプロセスなので、コンテナごと止まる。

## systemctl restart frr 相当（全デーモンを SIGTERM で再起動）

watchfrr 以外のデーモンを SIGTERM（`-9` ではない）で落とすと、watchfrr が `restart all` で全部起動し直す。

```sh
kill $(pidof mgmtd zebra bgpd staticd)

# 戻ったか確認
pidof mgmtd zebra bgpd staticd
ip -6 route show proto bgp    # 停止中もカーネル経路は残る
```

- SIGTERM なので zebra の `-r`（終了時にカーネル経路を残す）が効き、起動後は `-K 30` に従って古い経路を片付ける。
- BGP の相手側ノードは Graceful Restart の helper として、経路を stale で保持する。
- watchfrr の再起動間隔は lab の `docker-start` で `-m 1 -M 5` にしてある（デフォルトだと 60 秒から倍々で最大 600 秒待たされる）。
- watchfrr 自身は再起動しない（落とすとコンテナごと止まる）。

## 参考: セッションだけ張り直す（デーモンは落とさない）

```sh
vtysh -c 'clear bgp ipv6 unicast fd12::2'        # hard reset
vtysh -c 'clear bgp ipv6 unicast fd12::2 soft'   # soft reset（経路の再交換だけ）
```

## 状態確認

```sh
vtysh -c 'show bgp ipv6 unicast summary'
vtysh -c 'show bgp ipv6 unicast fd00::100/128'
vtysh -c 'show bgp neighbors fd12::2 graceful-restart'
ip -6 route show fd00::100
```
