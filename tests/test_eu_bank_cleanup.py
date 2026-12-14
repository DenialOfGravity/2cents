import app.intelligence as intelligence
import app.sync as sync


def test_normalize_merchant_strips_eu_wallet_and_terminal_prefixes():
    assert sync.normalize_merchant("Payconiq by Bancontact - Bakery Central") == "bakery central"
    assert sync.normalize_merchant("BANCONTACT / CCV*City Cinema") == "city cinema"
    assert sync.normalize_merchant("BANKSYS Coffee Corner Brussels") == "coffee corner brussels"
    assert sync.normalize_merchant("Wero: Sam Parker") == "sam parker"
    assert sync.normalize_merchant("Payconiq") == "payconiq"


def test_extract_person_name_multilingual_wrappers():
    assert (
        intelligence.extract_person_name(
            {"counterparty": "BANKSYS", "description": "Betaling van Alex Martin MEDEDELING: Diner"}
        )
        == "Alex Martin"
    )
    assert (
        intelligence.extract_person_name(
            {"counterparty": "Payconiq by Bancontact", "description": "Virement instantané de Claire Dupont MESSAGE: Concert"}
        )
        == "Claire Dupont"
    )
    assert (
        intelligence.extract_person_name(
            {"counterparty": "Wero", "description": "Paiement de Lucas Bernard BIC KREDBEBB"}
        )
        == "Lucas Bernard"
    )


def test_is_personal_account_deposit_nl_fr_and_corporate_rejection():
    assert intelligence.is_personal_account_deposit(
        {"amount": 25.0, "counterparty": "Payconiq", "description": "Betaling van Alex Martin MEDEDELING: Pizza"}
    )
    assert intelligence.is_personal_account_deposit(
        {"amount": 40.0, "counterparty": "BANKSYS", "description": "Virement de Claire Dupont COMMUNICATION: Cadeau"}
    )
    assert not intelligence.is_personal_account_deposit(
        {"amount": 40.0, "counterparty": "BANKSYS", "description": "Payment from Amazon EU Sarl REF 123"}
    )
    assert not intelligence.is_personal_account_deposit(
        {"amount": 40.0, "counterparty": "Wero", "description": "Random merchant payout without sender"}
    )
