from citypods.http import DEFAULT_TIMEOUT, LIBRARY_USER_AGENT, make_session
from citypods.providers.ballotpedia import parse_city_page

PAGE = "https://ballotpedia.org/Fort_Worth,_Texas"
API = "https://ballotpedia.org/wiki/api.php?action=parse&page=Fort_Worth,_Texas&format=json"
ROBOTS = "https://ballotpedia.org/robots.txt"


def show(label, url, ua=None):
    with make_session() as s:
        r = s.get(url, timeout=DEFAULT_TIMEOUT, headers={"User-Agent": ua} if ua else {})
    keep = ("server", "x-amzn-waf-action", "x-cache", "content-type", "cf-mitigated")
    headers = {k: v for k, v in r.headers.items() if k.lower() in keep}
    rows = len(parse_city_page(r.content, url))
    print(label, r.status_code, len(r.content), "rows", rows, headers, r.content[:300])


show("page browser-ua", PAGE)
show("page library-ua", PAGE, LIBRARY_USER_AGENT)
show("api", API)
show("robots", ROBOTS)
