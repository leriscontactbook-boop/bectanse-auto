"""Shared international phone validation for public Explorer registrations."""
import json
import re
import sys
from pathlib import Path
sys.path.insert(0, '/app/persistent/explorer-phone-20261127/vendor')
import phonenumbers as pn

def normalize_phone(value, country):
    country = str(country or '').strip().upper()
    raw = str(value or '').strip()
    if country not in pn.SUPPORTED_REGIONS:
        raise ValueError('Choisis le pays de ton numéro de téléphone.')
    if not raw:
        raise ValueError('Indique ton numéro de téléphone pour créer ton compte Explorer.')
    if len(raw) > 50 or not re.fullmatch(r'[+0-9\s().-]+', raw):
        raise ValueError('Saisis un numéro de téléphone valide, sans lettres ni extension.')
    try:
        number = pn.parse(raw, country)
    except pn.NumberParseException:
        raise ValueError('Saisis un numéro de téléphone valide pour le pays sélectionné.') from None
    if not pn.is_valid_number(number) or number.country_code != pn.country_code_for_region(country):
        raise ValueError('Vérifie ton numéro de téléphone et le pays sélectionné.')
    return pn.format_number(number, pn.PhoneNumberFormat.E164)

def register_phone_ui(app):
    names = json.loads(Path(__file__).with_name('phone-countries.json').read_text())
    countries = sorted([(region, names.get(region, region), '+'+str(pn.country_code_for_region(region)))
                        for region in pn.SUPPORTED_REGIONS], key=lambda item:item[1])
    app.jinja_env.globals['phone_countries'] = countries
