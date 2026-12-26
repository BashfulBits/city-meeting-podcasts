- **City logo review options and two-color duotone.** Logo discovery now retries city-site
  pages with the default library User-Agent when a municipal firewall returns 403/406 for the
  browser User-Agent, so `site_crawl` and `site_metadata` options show up beside `logo_cdn` in
  the review issues. Duotone now turns the logo into a true two-color logo using the city
  palette (`City.colors`), mapping each visible pixel to the nearest palette color instead of
  averaging the logo into a grayscale gradient. The duotone cover also uses the city palette
  for its tile and banner, and opaque white logo backgrounds become transparent.
