#!/usr/bin/env python3
"""lab.yaml と各ノードの frr.conf を生成する。 python3 gen.py"""
import os

VRFS = [1, 2, 3]            # 1 = 1-conv
AZ = {"a": 1, "b": 2, "c": 3}
FABRIC_AS = 65000           # 全 AZ / 全 VRF の fabric で共通
TOP_AS = 65500              # 全 VRF の top で共通 (わざとプライベート)
EXT_AS = {v: 64600 + v for v in VRFS}   # VRF ごとに別 (わざとプライベート)
PREPEND = 2


def vrt_as(az, v):
    return 65100 + AZ[az] * 10 + v


# ---------------------------------------------------------------- nodes
nodes = {}   # name -> dict(asn, kind, az, vrf)
for v in VRFS:
    nodes[f"ext{v}"] = dict(asn=EXT_AS[v], kind="ext", vrf=v)
    nodes[f"top{v}"] = dict(asn=TOP_AS, kind="top", vrf=v)
for az in ("a", "b"):
    for v in VRFS:
        nodes[f"f{az}{v}"] = dict(asn=FABRIC_AS, kind="fabric", az=az, vrf=v)
        nodes[f"v{az}{v}"] = dict(asn=vrt_as(az, v), kind="vrt", az=az, vrf=v)
nodes["fc1"] = dict(asn=FABRIC_AS, kind="fabric", az="c", vrf=1)
nodes["vc1"] = dict(asn=vrt_as("c", 1), kind="vrt", az="c", vrf=1)
for n in nodes.values():
    n["ifs"] = []      # (ifname, myip, peername, peerip)

# ---------------------------------------------------------------- links
links = []
for v in VRFS:
    links.append((f"ext{v}", f"top{v}"))
    links.append((f"top{v}", f"fa{v}"))
    links.append((f"top{v}", f"fb{v}"))
    links.append((f"top{v}", "fc1"))
    links.append((f"fa{v}", f"va{v}"))
    links.append((f"fb{v}", f"vb{v}"))
    links.append((f"fa{v}", f"fb{v}"))          # 横 (同じ VRF 同士)
links.append(("fc1", "vc1"))
links.append(("fa1", "fc1"))                    # 横 (1-conv 同士)
links.append(("fb1", "fc1"))

ep = []
for i, (x, y) in enumerate(links, start=1):
    xi, yi = f"eth{len(nodes[x]['ifs']) + 1}", f"eth{len(nodes[y]['ifs']) + 1}"
    xip, yip = f"192.168.{i}.1", f"192.168.{i}.2"
    nodes[x]["ifs"].append((xi, xip, y, yip))
    nodes[y]["ifs"].append((yi, yip, x, xip))
    ep.append(f'    - endpoints: ["{x}:{xi}", "{y}:{yi}"]')


# ---------------------------------------------------------------- frr.conf
def lo_prefixes(name, n):
    if n["kind"] == "ext":
        return [f"100.{n['vrf']}.0.1/24", f"100.{n['vrf']}.1.1/24"]
    if n["kind"] == "vrt":
        return [f"10.{n['vrf']}.{AZ[n['az']]}.1/24"]
    return []


def net(p):
    a, m = p.split("/")
    o = a.split(".")
    return f"{o[0]}.{o[1]}.{o[2]}.0/{m}"


def conf(name, n):
    L = ["frr defaults traditional", f"hostname {name}", "service integrated-vtysh-config", "!"]
    for ifn, ip, _, _ in n["ifs"]:
        L += [f"interface {ifn}", f" ip address {ip}/30", "!"]
    if lo_prefixes(name, n):
        L.append("interface lo")
        L += [f" ip address {p}" for p in lo_prefixes(name, n)]
        L.append("!")
    if n["kind"] == "ext":
        L += ["ip route 0.0.0.0/0 blackhole", "!"]

    nbr = [(ip, peer) for _, _, peer, ip in n["ifs"]]
    rid = n["ifs"][0][1]
    k = n["kind"]
    pol = []           # route-map / list 定義
    nb_lines = []      # router bgp 直下
    af_lines = []      # address-family ipv4 unicast

    if k == "ext":
        v = n["vrf"]
        pol += [f"route-map TO-TOP permit 10",
                f" set as-path prepend {' '.join([str(n['asn'])] * PREPEND)}", "!"]
        for ip, peer in nbr:
            nb_lines.append(f" neighbor {ip} remote-as {TOP_AS}")
            af_lines.append(f"  neighbor {ip} route-map TO-TOP out")
        af_lines += ["  network 0.0.0.0/0", f"  network 100.{v}.0.0/24", f"  network 100.{v}.1.0/24"]

    elif k == "top":
        # 素通し: ext からの default+詳細、fabric からの vRT 経路を全部配る
        for ip, peer in nbr:
            nb_lines.append(f" neighbor {ip} remote-as {nodes[peer]['asn']}")

    elif k == "vrt":
        for ip, peer in nbr:
            nb_lines.append(f" neighbor {ip} remote-as {FABRIC_AS}")
        af_lines += [f"  network {net(p)}" for p in lo_prefixes(name, n)]

    elif k == "fabric":
        az, v = n["az"], n["vrf"]
        own = f"{FABRIC_AS}:{AZ[az]}{v}"
        pol += [
            "! --- コミュニティ設計 ---",
            f"!  65000:<az><vrf> : その AZ の vRT が originate した経路 (a=1,b=2,c=3)",
            f"!  65000:100<vrf>  : top<vrf> から受け取った経路",
            "ip prefix-list DEFAULT-ONLY seq 5 permit 0.0.0.0/0",
            f"bgp community-list standard OWN-VRT permit {own}",
        ]
        # この fabric の VRF に属する経路 (横に流してよいもの)
        pol.append(f"bgp community-list standard VRF{v} permit {FABRIC_AS}:100{v}")
        for azn in AZ.values():
            pol.append(f"bgp community-list standard VRF{v} permit {FABRIC_AS}:{azn}{v}")
        pol += ["!",
                "route-map FROM-VRT permit 10", f" set community {own} additive", "!",
                "route-map TO-VRT permit 10", " match ip address prefix-list DEFAULT-ONLY", "!",
                "! top へは自 AZ の vRT 経路だけ (top 由来は remove-private-as で top の AS が",
                "! 消えて loop 検知が効かないので、ここで止める)",
                "route-map TO-TOP permit 10", " match community OWN-VRT", "!",
                "! 横 (iBGP) へは同じ VRF の経路だけ",
                "route-map TO-PEER permit 10", f" match community VRF{v}", "!"]
        for tv in VRFS:
            pol += [f"route-map FROM-TOP{tv} permit 10",
                    f" set community {FABRIC_AS}:100{tv} additive", "!"]
        for ip, peer in nbr:
            pk = nodes[peer]["kind"]
            if pk == "vrt":
                nb_lines.append(f" neighbor {ip} remote-as {nodes[peer]['asn']}")
                af_lines += [f"  neighbor {ip} route-map FROM-VRT in",
                             f"  neighbor {ip} route-map TO-VRT out"]
            elif pk == "top":
                tv = nodes[peer]["vrf"]
                nb_lines.append(f" neighbor {ip} remote-as {TOP_AS}")
                af_lines += [f"  neighbor {ip} route-map FROM-TOP{tv} in",
                             f"  neighbor {ip} route-map TO-TOP out",
                             f"  neighbor {ip} remove-private-AS"]
                if az == "c":
                    af_lines.append(f"  neighbor {ip} allowas-in 1")
            elif pk == "fabric":
                nb_lines.append(f" neighbor {ip} remote-as {FABRIC_AS}")
                af_lines += [f"  neighbor {ip} next-hop-self",
                             f"  neighbor {ip} route-map TO-PEER out"]

    L += pol
    L += [f"router bgp {n['asn']}", f" bgp router-id {rid}",
          " no bgp ebgp-requires-policy", " no bgp network import-check"]
    L += nb_lines
    L += [" !", " address-family ipv4 unicast"] + af_lines + [" exit-address-family", "!"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- write
here = os.path.dirname(os.path.abspath(__file__))
y = ["# gen.py で生成", "name: mvf", "topology:", "  defaults:", "    kind: linux",
     "    image: quay.io/frrouting/frr:10.5.0", "    binds:",
     "      - ./daemons:/etc/frr/daemons", "      - ./vtysh.conf:/etc/frr/vtysh.conf",
     "    exec:", "      - ip route del default   # mgmt の default を消して BGP の default を使う",
     "  nodes:"]
for name, n in nodes.items():
    os.makedirs(os.path.join(here, "cfg", name), exist_ok=True)
    with open(os.path.join(here, "cfg", name, "frr.conf"), "w") as f:
        f.write(conf(name, n))
    y += [f"    {name}:", "      binds:", f"        - ./cfg/{name}/frr.conf:/etc/frr/frr.conf"]
y.append("  links:")
y += ep
with open(os.path.join(here, "lab.yaml"), "w") as f:
    f.write("\n".join(y) + "\n")
print("generated", len(nodes), "nodes,", len(links), "links")
