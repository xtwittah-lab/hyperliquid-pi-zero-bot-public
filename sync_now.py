import json, pathlib
import bot as hl_bot

p_flag = pathlib.Path('/home/pi/hyperliquid-bot/paused.flag')
if p_flag.exists():
    p_flag.unlink()

cfg = hl_bot.load_config()
b = hl_bot.HyperliquidBot(cfg)
mids = b.info.all_mids()
b.sync_live_equity_and_positions(mids)

pos = b.state.get('positions', {})
if 'ETH' in pos and pos['ETH'].get('side') == 'LONG':
    pos['ETH']['strategy'] = 'donchian_atr'
    pos['ETH']['stop_px'] = 2312.2
    pos['ETH']['tp_px'] = 0.0
    pos['ETH']['reason'] = 'Donchian_long(synced_to_pi)'
if 'HYPE' in pos and pos['HYPE'].get('side') == 'SHORT':
    pos['HYPE']['strategy'] = 'bb_rsi_mr'
    pos['HYPE']['stop_px'] = 82.873
    pos['HYPE']['tp_px'] = 78.493
    pos['HYPE']['reason'] = 'BB_RSI_short(synced_to_pi)'

hl_bot.save_state(b.state)
fe_orders = b.info.frontend_open_orders(b.account_address)
for c in list(pos.keys()):
    res = b.sync_onchain_triggers(c, fe_orders=fe_orders)
    print('SYNC_TRIG:', c, res)
print('PI_SYNC_COMPLETE_EQUITY:', b.state.get('equity_usdc'))
