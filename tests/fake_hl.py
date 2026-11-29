"""Tiny in-memory Hyperliquid simulator for carry / equity tests (no network)."""
import time
from types import SimpleNamespace


class FakeHL:
    SPOT = {"@107": ("HYPE", 2), "@142": ("UBTC", 5)}

    def __init__(self, perp_usdc=1000.0, spot=None, mids=None, funding_rate=1.25e-05):
        self.perp_usdc = perp_usdc                     # perp cash (USDC) incl. realized pnl
        self.spot = dict(spot or {})                    # token -> qty (incl. USDC)
        self.mids = dict(mids or {"HYPE": "94.10", "@107": "94.08", "BTC": "80756", "@142": "80690", "ETH": "2400"})
        self.pos = {}                                   # coin -> {szi, entryPx, lev_type, lev, margin}
        self.leverage = {}
        self.fills = []
        self.funding_rows = []
        self.funding_rate = funding_rate
        self.fail = {}                                  # coin -> n orders to reject
        self.transfer_allowed = False                   # API agent wallet: rejected
        self.spot_state_fail = False
        self.calls = []
        self._oid = 1000
        self.info = SimpleNamespace(coin_to_asset={"BTC": 0, "ETH": 1, "HYPE": 159}, name_to_coin={"BTC": "BTC", "ETH": "ETH", "HYPE": "HYPE"},
                                    asset_to_sz_decimals={0: 5, 1: 4, 159: 2})

    # ---------- info side ----------
    def all_mids(self, dex=""):
        return dict(self.mids)

    def _upnl(self, coin, p):
        return p["szi"] * (float(self.mids[coin]) - p["entryPx"])

    def user_state(self, addr, dex=""):
        av = self.perp_usdc + sum(self._upnl(c, p) for c, p in self.pos.items())
        used = sum(p["margin"] for p in self.pos.values())
        return {
            "marginSummary": {"accountValue": str(av)},
            "withdrawable": str(max(0.0, av - used)),
            "assetPositions": [{"position": {"coin": c, "szi": str(p["szi"]), "entryPx": str(p["entryPx"]),
                                             "leverage": {"type": p["lev_type"], "value": p["lev"]}}} for c, p in self.pos.items()],
        }

    def spot_user_state(self, addr):
        self.calls.append(("spot_user_state", addr))
        if self.spot_state_fail:
            raise RuntimeError("spot endpoint down")
        assert addr == addr.lower(), "spot state must be queried with lowercase address"
        return {"balances": [{"coin": t, "token": 0, "total": str(q), "hold": "0.0", "entryNtl": "0.0"} for t, q in self.spot.items() if q != 0]}

    def spot_meta(self):
        return {"tokens": [{"index": 0, "name": "USDC", "szDecimals": 8}, {"index": 150, "name": "HYPE", "szDecimals": 2},
                           {"index": 197, "name": "UBTC", "szDecimals": 5}],
                "universe": [{"name": "@107", "index": 107, "tokens": [150, 0]}, {"name": "@142", "index": 142, "tokens": [197, 0]}]}

    def funding_history(self, coin, start, end=None):
        return [{"coin": coin, "fundingRate": str(self.funding_rate), "time": start + i * 3600000} for i in range(168)]

    def user_funding_history(self, user, start, end=None):
        return [r for r in self.funding_rows if r["time"] >= start]

    def user_fills(self, addr):
        return list(reversed(self.fills))

    def frontend_open_orders(self, addr):
        return []

    # ---------- exchange side ----------
    def update_leverage(self, lev, coin, is_cross=True):
        self.calls.append(("update_leverage", lev, coin, is_cross))
        if coin in self.pos and (self.pos[coin]["lev_type"] == "cross") != is_cross:
            return {"status": "err", "response": "Cannot switch leverage type with open position."}
        self.leverage[coin] = (lev, "cross" if is_cross else "isolated")
        return {"status": "ok", "response": {"type": "default"}}

    def update_isolated_margin(self, amount, coin):
        self.calls.append(("update_isolated_margin", amount, coin))
        self.pos[coin]["margin"] += amount
        return {"status": "ok", "response": {"type": "default"}}

    def usd_class_transfer(self, amount, to_perp):
        self.calls.append(("usd_class_transfer", amount, to_perp))
        if not self.transfer_allowed:
            return {"status": "err", "response": "Must be signed by user, not agent"}
        if to_perp:
            self.spot["USDC"] -= amount; self.perp_usdc += amount
        else:
            self.perp_usdc -= amount; self.spot["USDC"] = self.spot.get("USDC", 0) + amount
        return {"status": "ok", "response": {"type": "default"}}

    def _ok_fill(self, coin, sz, px, oid, fee, fee_tok):
        self.fills.append({"coin": coin, "px": str(px), "sz": str(sz), "oid": oid, "fee": str(fee), "feeToken": fee_tok, "time": int(time.time() * 1000)})
        return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"filled": {"totalSz": str(sz), "avgPx": str(px), "oid": oid}}]}}}

    def order(self, coin, is_buy, sz, limit_px, order_type, reduce_only=False):
        self.calls.append(("order", coin, is_buy, sz, limit_px, reduce_only))
        assert "Ioc" in str(order_type)
        if coin.startswith("@"):
            assert coin in self.info.coin_to_asset, "spot asset not registered on exchange.info"
            assert self.info.coin_to_asset[coin] == 10000 + int(coin[1:])
        if self.fail.get(coin, 0) > 0:
            self.fail[coin] -= 1
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "Order could not immediately match"}]}}}
        self._oid += 1
        px = float(self.mids[coin])
        if coin.startswith("@"):
            tok, _ = self.SPOT[coin]
            if is_buy:
                cost = sz * px
                if self.spot.get("USDC", 0) < cost:
                    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "Insufficient spot balance"}]}}}
                self.spot["USDC"] -= cost
                fee = sz * 0.0007
                self.spot[tok] = self.spot.get(tok, 0) + sz - fee
                return self._ok_fill(coin, sz, px, self._oid, fee, tok)
            if self.spot.get(tok, 0) + 1e-12 < sz:
                return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "Insufficient balance"}]}}}
            self.spot[tok] -= sz
            fee = sz * px * 0.0007
            self.spot["USDC"] = self.spot.get("USDC", 0) + sz * px - fee
            return self._ok_fill(coin, sz, px, self._oid, fee, "USDC")
        # perp
        fee = sz * px * 0.00045
        self.perp_usdc -= fee
        p = self.pos.get(coin)
        delta = sz if is_buy else -sz
        if p is None:
            if reduce_only:
                return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "Reduce only order would increase position"}]}}}
            lev, lt = self.leverage.get(coin, (2, "cross"))
            self.pos[coin] = {"szi": delta, "entryPx": px, "lev_type": lt, "lev": lev, "margin": sz * px / lev}
        else:
            new = p["szi"] + delta
            if reduce_only and abs(new) > abs(p["szi"]):
                return {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "Reduce only order would increase position"}]}}}
            closed = min(abs(delta), abs(p["szi"])) if (p["szi"] * delta < 0) else 0.0
            if closed:
                pnl = closed * (px - p["entryPx"]) * (1 if p["szi"] > 0 else -1)
                self.perp_usdc += pnl
                p["margin"] *= (abs(p["szi"]) - closed) / abs(p["szi"])
            if abs(new) < 1e-12:
                del self.pos[coin]
            else:
                p["szi"] = new
        return self._ok_fill(coin, sz, px, self._oid, fee, "USDC")

    def total_equity(self):
        av = float(self.user_state("x")["marginSummary"]["accountValue"])
        tok_px = {"HYPE": float(self.mids["@107"]), "UBTC": float(self.mids["@142"]), "USDC": 1.0}
        return av + sum(q * tok_px[t] for t, q in self.spot.items())
