# frr-multivrf-fabric

`./deploy.sh` (gen.py で cfg/ と lab.yaml を生成して deploy) / `./destroy.sh`

```
ext1(64601) ext2(64602) ext3(64603)      default + 100.<vrf>.{0,1}.0/24, prepend x2
   |           |           |
 top1        top2        top3            全部 AS65500
  | \ \       | \ \       | \ \
 fa1 fb1 \   fa2 fb2 \   fa3 fb3 \       fabric は全部 AS65000
  |   |   `---|---|---`---|---|--- fc1   fc1(1-conv) は top1/2/3 全部と接続, allowas-in 1
 va1 vb1     va2 vb2     va3 vb3   vc1   vRT 651<az><vrf>, 10.<vrf>.<az>.0/24
横(iBGP): fa1-fb1-fc1 (三角), fa2-fb2, fa3-fb3
```

## コミュニティ (fabric で付与)
- `65000:<az><vrf>` vRT が originate (a=1,b=2,c=3)  例 a の VRF2 = 65000:12
- `65000:100<vrf>`  top<vrf> から受信

## fabric のポリシー
| 向き | 内容 |
|---|---|
| → vRT | default のみ |
| → top | 自 AZ の vRT 経路 (`OWN-VRT`) のみ + remove-private-AS |
| → 横 iBGP | 自 VRF のコミュニティを持つ経路のみ (fc1 は VRF2/3 由来を a/b に流さない) |
| ← top (fc1) | allowas-in 1 (a/b の VRF2/3 vRT 経路を top 経由で受けるため) |
