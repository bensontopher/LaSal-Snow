# La Sal Mountains snow tracker

Daily snow, temperature and wind for the La Sal Mountains near Moab, Utah (2026–27 season, metric units).

Live page: https://bensontopher.github.io/LaSal-Snow/

- Gold Basin SNOTEL (NRCS 1304, 10,070 ft): snow depth, snow water equivalent, precipitation, temperature, density
- Pre-Laurel Peak wind station (LSL, 11,706 ft): daily average wind, peak gust and direction, from MesoWest or the National Weather Service API

A GitHub Actions job (`.github/workflows/update.yml`) runs `update.py` every morning at about 4:13 am Mountain time (backup run at 5:43), adds the newest days to `data.json`, and republishes the page.

Not an avalanche forecast: see the Utah Avalanche Center's Moab forecast.
