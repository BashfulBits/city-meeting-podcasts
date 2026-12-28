from citypods.http import LIBRARY_USER_AGENT, USER_AGENT, make_session
from citypods.providers.citycouncil import parse_council_page

A = "https://www.arlingtontx.gov/Government/City-Government/City-Council/City-Council-Members"
PAGES = {
    "addison": "https://www.addisontx.gov/Government/City-Council",
    "arlington": A,
    "austin": "https://www.austintexas.gov/council",
    "dallas": "https://dallascityhall.com/government/Pages/contact_mcc.aspx",
    "denton-county": "https://www.dentoncounty.gov/165/Commissioners-Court",
    "denton": "https://www.cityofdenton.com/242/Public-Meetings",
    "fort-worth": "https://www.fortworthtexas.gov/government/elected-officials",
    "gainesville": "https://gainesville.tx.us/132/City-Council",
    "pflugerville": "https://pflugervilletx.gov/148/City-Council",
    "san-antonio": "https://www.sa.gov/Directory/Departments/Mayor-Council/City-Council",
    "travis-county": "https://www.traviscountytx.gov/commissioners-court",
    "waco": "https://www.waco-texas.com/Government/City-Council",
}
for name, url in PAGES.items():
    for label, ua in (("browser", USER_AGENT), ("library", LIBRARY_USER_AGENT)):
        try:
            with make_session() as s:
                r = s.get(url, timeout=30, headers={"User-Agent": ua})
        except Exception as e:
            print("RESULT", name, label, type(e).__name__)
            continue
        cards = r.text.count("list-item-title")
        rows = len(parse_council_page(r.content, url))
        print("RESULT", name, label, r.status_code, len(r.content), "rows", rows, "cards", cards)
        if r.status_code == 200:
            break
