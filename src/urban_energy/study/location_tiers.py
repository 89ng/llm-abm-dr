"""Swiss Federal Statistical Office location tiers for the study communes."""

# Cugy (VD), 5516, is Intermediate in STALAN2012 and Urban in STALAN2020.
STALAN2012 = {
    "Urban": (5581, 5583, 5584, 5585, 5586, 5587, 5588, 5589, 5590, 5591, 5592,
              5606, 5624, 5627, 5635, 5648, 5651),
    "Intermediate": (5515, 5516, 5523, 5527, 5582, 5806),
    "Rural": (5514, 5611, 5792, 5799),
}
LOCATION_BY_COMMUNE = {str(commune): tier for tier, communes in STALAN2012.items() for commune in communes}
