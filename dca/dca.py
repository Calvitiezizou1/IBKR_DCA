import json
import logging
import math
import yfinance as yf
from ib_insync import *

# --- CONFIGURATION ---
logging.basicConfig(level=logging.ERROR, format='%(levelname)s | %(message)s')

BASE_CURRENCY = 'EUR'
####################################################################################
#il faut l'actualiser avec la formule               DRIFT_THRESHOLD * CAPITALTOTAL
####################################################################################
MIN_ORDER_VALUE = 25.0  # Seuil minimal de transaction en EUR ( il faut l'actualiser avec la formule DRIFT_THRESHOLD * CAPITALTOTAL )
DRIFT_THRESHOLD = 0.03  # Seuil de déclenchement (3%)

# --- FONCTIONS UTILITAIRES ---
def load_allocation(filepath="allocation2.json"):
    with open(filepath, 'r') as file:
        return json.load(file)

def get_account_data(ib, base_currency):
    account_values = ib.accountValues()
    
    # 'NetLiquidation' donne la valeur liquidative totale de tout le compte, convertie dans la devise de base.
    net_liq = next((float(v.value) for v in account_values if v.tag == 'NetLiquidation' and v.currency == base_currency), 0.0)
    
    # 'TotalCashValue' donne le solde cash total consolidé. Fallback sur 'CashBalance' si introuvable.
    cash = next((float(v.value) for v in account_values if v.tag == 'TotalCashValue' and v.currency == base_currency), 0.0)
    if cash == 0.0:
        cash = next((float(v.value) for v in account_values if v.tag == 'CashBalance' and v.currency == base_currency), 0.0)
        
    return net_liq, cash

def get_positions(ib):
    positions = ib.positions()
    return {p.contract.symbol: p.position for p in positions}

def get_portfolio_details(ib):
    portfolio = ib.portfolio()
    details = {}
    for item in portfolio:
        symbol = item.contract.symbol
        avg_cost = item.averageCost
        mkt_price = item.marketPrice
        pnl = item.unrealizedPNL
        
        # Calcul de la performance de la position
        perf_pct = (mkt_price - avg_cost) / avg_cost if avg_cost > 0 else 0.0
        
        details[symbol] = {
            "quantite": item.position,
            "prix_moyen": avg_cost,
            "prix_actuel": mkt_price,
            "pnl_latent": pnl,
            "performance_pct": perf_pct
        }
    return details

def get_price(ib, contract):
    # 1. Tentative de lecture via Interactive Brokers
    ib.reqMarketDataType(4)  # 4 = Delayed
    ticker = ib.reqMktData(contract, '', False, False)
    ib.sleep(1)
    price = ticker.last if ticker.last > 0 else ticker.close

    # 2. Fallback vers Yahoo Finance si IBKR bloque
    if not price or math.isnan(price):
        yf_symbol = contract.symbol
        
        # --- AJOUT DU MAPPING POUR L'URANIUM ALLEMAND ---
        if contract.symbol == "U3O8":
            yf_symbol = "U3O8.DE"    # Ticker Yahoo pour Xetra/Francfort
        # ------------------------------------------------
        if contract.symbol == "VWCE":
            yf_symbol = "VWCE.DE"  # Xetra
        # Mapping existant pour les autres places
        elif contract.symbol == "HO":
            yf_symbol = "HO.PA"      
        elif contract.symbol == "CI2":
            yf_symbol = "CI2.PA"     
        elif contract.symbol == "ASML" and contract.currency == "EUR":
            yf_symbol = "ASML.AS"    
            
        try:
            price = yf.Ticker(yf_symbol).fast_info['lastPrice']
        except Exception as e:
            logging.error(f"Prix introuvable sur Yahoo pour {yf_symbol} : {e}")
            price = None
            
    return price

def get_forex_rate(ib, base, asset_currency):
    if base == asset_currency:
        return 1.0
    contract = Forex(f"{base}{asset_currency}")
    ib.qualifyContracts(contract)
    ticker = ib.reqMktData(contract, '', False, False)
    ib.sleep(1)
    return ticker.last if ticker.last > 0 else ticker.close

# --- GÉNÉRATEUR DE SIGNAUX ---
def generate_report(ib, allocation):
    net_liq, cash = get_account_data(ib, BASE_CURRENCY)
    if net_liq <= 0:
        print("Erreur: Valeur liquidative nulle. Vérifie ta connexion.")
        return

    positions = get_positions(ib)
    portfolio_details = get_portfolio_details(ib) # Récupération des performances
    
    buy_signals = []
    sell_signals = []
    ignored_signals = []

    print("\n[Traitement en cours] Synchronisation des données du marché...")

    for symbol, data in allocation.items():
        contract = Stock(symbol, data["exchange"], data["currency"])
        try:
            ib.qualifyContracts(contract)
        except:
            pass 
            
        price = get_price(ib, contract)
        if not price or math.isnan(price):
            ignored_signals.append(f"{symbol} : Prix introuvable.")
            continue

        asset_currency = data["currency"]
        fx_rate = get_forex_rate(ib, BASE_CURRENCY, asset_currency)
        if not fx_rate or math.isnan(fx_rate):
            ignored_signals.append(f"{symbol} : Taux de change introuvable.")
            continue

        weight = data["weight"]
        target_value_base = net_liq * weight
        target_value_asset = target_value_base * fx_rate

        current_qty = positions.get(symbol, 0)
        current_value_asset = current_qty * price
        current_value_base = current_value_asset / fx_rate if fx_rate else 0
        
        current_weight = current_value_base / net_liq
        drift = abs(current_weight - weight)

        if drift < DRIFT_THRESHOLD:
            ignored_signals.append(f"{symbol.ljust(5)} | Équilibré (Dérive {drift:.2%} < {DRIFT_THRESHOLD:.2%})")
            continue

        delta_value_asset = target_value_asset - current_value_asset
        delta_value_base = target_value_base - current_value_base

        if abs(delta_value_base) < MIN_ORDER_VALUE:
            ignored_signals.append(f"{symbol.ljust(5)} | Montant ({abs(delta_value_base):.2f} EUR) < Plancher {MIN_ORDER_VALUE} EUR")
            continue

        montant_exact = abs(delta_value_asset)
        action_text = f"Pour {montant_exact:>7.2f} {asset_currency} de {symbol.ljust(5)} | Poids Actuel: {current_weight:>5.2%} -> Cible: {weight:>5.2%}"
        
        if delta_value_asset > 0:
            buy_signals.append(action_text)
        else:
            sell_signals.append(action_text)

    # --- AFFICHAGE DU TABLEAU DE BORD ---
    print("\n=========================================================")
    print("           RAPPORT DE RÉÉQUILIBRAGE DE LA MATRICE         ")
    print("=========================================================")
    print(f"Capital Total (Net Liq) : {net_liq:.2f} {BASE_CURRENCY}")
    print(f"Liquidités (Cash)       : {cash:.2f} {BASE_CURRENCY}")
    print("---------------------------------------------------------")
    
    print("\n📊 PERFORMANCES LATENTES :")
    if portfolio_details:
        for sym, detail in sorted(portfolio_details.items()):
            perf = detail['performance_pct']
            pnl = detail['pnl_latent']
            sign = "+" if perf >= 0 else ""
            print(f"  {sym.ljust(5)} | Perf: {sign}{perf:.2%} | PnL: {sign}{pnl:.2f}")
    else:
        print("  Aucune position ouverte.")

    print("\n🟢 ACHATS À EFFECTUER (Montant en devise locale) :")
    if buy_signals:
        for signal in sorted(buy_signals):
            print("  [+] Acheter " + signal)
    else:
        print("  Aucun achat requis.")

    print("\n🔴 VENTES À EFFECTUER (Montant en devise locale) :")
    if sell_signals:
        for signal in sorted(sell_signals):
            print("  [-] Vendre  " + signal)
    else:
        print("  Aucune vente requise.")

    print("\n⚪ ACTIFS IGNORÉS :")
    if ignored_signals:
        for signal in sorted(ignored_signals):
            print("  [~] " + signal)
    else:
        print("  Aucun.")
        
    print("\n=========================================================\n")

# --- EXÉCUTION PRINCIPALE ---
if __name__ == "__main__":
    ib = IB()
    try:
        ib.connect('127.0.0.1', 4001, clientId=1)
        allocation_cible = load_allocation()
        generate_report(ib, allocation_cible)
    except Exception as e:
        print(f"\nErreur de connexion à IB Gateway: {e}")
    finally:
        ib.disconnect()