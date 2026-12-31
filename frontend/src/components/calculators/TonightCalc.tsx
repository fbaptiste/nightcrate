import { useEffect, useMemo, useRef, useState } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { fetchTonight, type TonightResponse } from "@/api/calculators";
import { forecastQueryOptions } from "@/api/weather";
import CalculatorAboutSection from "@/components/rigs/CalculatorAboutSection";
import { useCalculatorLocation } from "@/components/calculators/CalculatorLocationBar";
import MoonPhaseIcon from "@/components/weather/MoonPhaseIcon";
import NightCard from "@/components/weather/NightCard";
import { moonEvents } from "@/lib/moonEvents";
import { buildClock } from "@/lib/weatherVerdict";
import { tonightDate } from "@/lib/timezoneDate";
import { useSettingsStore } from "@/stores/settingsStore";
import { useNow } from "@/hooks/useNow";

const DASH = "—";

/** Uniform card height across every Paper on the page, picked to fit
 *  the tallest natural content (the headline-durations panel) with a
 *  small buffer. All five cards (imaging quality, headlines, evening,
 *  morning, moon) use this so the page reads as a tidy grid. */
const CARD_HEIGHT = 168;

/** Concise descriptions of each lunar phase for the moon-phase tooltip.
 *  Keyed lowercase so backend casing variations match. */
const MOON_PHASE_DESCRIPTIONS: Record<string, string> = {
  "new moon":
    "Not visible from Earth; the Moon is between Earth and the Sun with its lit side facing away.",
  "waxing crescent":
    "Less than half lit and growing; a thin sliver visible after sunset, between new moon and first quarter.",
  "first quarter":
    "Half lit (right side in the Northern Hemisphere) and growing; the Moon is one-quarter of the way through its cycle.",
  "waxing gibbous":
    "More than half lit and growing; between first quarter and full moon.",
  "full moon":
    "Fully illuminated; Earth sits between the Sun and Moon, with the lit face pointing toward us.",
  "waning gibbous":
    "More than half lit and shrinking; between full moon and last quarter.",
  "last quarter":
    "Half lit (left side in the Northern Hemisphere) and shrinking; also called third quarter, the Moon is three-quarters through its cycle.",
  "third quarter":
    "Half lit (left side in the Northern Hemisphere) and shrinking; also called third quarter, the Moon is three-quarters through its cycle.",
  "waning crescent":
    "Less than half lit and shrinking; a thin sliver visible before sunrise, between last quarter and new moon.",
};

function moonPhaseDescription(name: string | null | undefined): string {
  if (!name) return "";
  return (
    MOON_PHASE_DESCRIPTIONS[name.toLowerCase()] ??
    "Phase of the Moon as seen from Earth — describes how much of the lit hemisphere is currently visible."
  );
}

/** Hours (float) → "Nh MM m" rounded to the nearest minute. */
function formatDurationHours(hours: number | null | undefined): string {
  if (hours == null || !isFinite(hours) || hours <= 0) return `0h 0m`;
  const totalMin = Math.round(hours * 60);
  const h = Math.floor(totalMin / 60);
  const m = totalMin - h * 60;
  return `${h}h ${m}m`;
}

function evaluatedLabel(iso: string, timezone: string): string {
  try {
    return new Intl.DateTimeFormat(undefined, {
      timeZone: timezone,
      hour: "numeric",
      minute: "2-digit",
    }).format(new Date(iso));
  } catch {
    return new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
}

/**
 * "Tonight at a glance" — darkness totals, twilight/sunrise transitions,
 * imaging quality, and moon info for the selected location and date.
 */
export default function TonightCalc() {
  const { locationId, location } = useCalculatorLocation();
  const { pathname } = useLocation();
  const now = useNow(15_000);
  const routeActive = pathname === "/tonight";
  const timezone =
    location?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone;
  const [date, setDate] = useState(() => tonightDate(timezone));
  const dateWasPicked = useRef(false);
  const units = useSettingsStore((state) => state.settings?.weather_units ?? "metric");

  // Re-seed the observing night whenever the display timezone changes.
  useEffect(() => {
    dateWasPicked.current = false;
    setDate(tonightDate(timezone));
  }, [timezone]);

  const { data, isLoading, error } = useQuery<TonightResponse>({
    queryKey: ["calc-tonight", locationId, date],
    queryFn: () => fetchTonight(locationId!, date),
    enabled: locationId != null && Boolean(date),
  });

  const forecastQuery = useQuery({
    ...forecastQueryOptions(locationId ?? 0),
    enabled: routeActive && locationId != null,
    refetchInterval: routeActive && locationId != null ? 60_000 : false,
  });
  const forecast = forecastQuery.data;
  const forecastNotCurrent = Boolean(
    forecast
      && (now - Date.parse(forecast.evaluated_at) > 3 * 60_000 || forecastQuery.isRefetchError),
  );

  // An unedited date follows the backend's noon-to-noon anchor whenever the
  // shared forecast refreshes. A date explicitly chosen by the user stays put.
  useEffect(() => {
    if (!dateWasPicked.current && forecastQuery.dataUpdatedAt > 0) {
      setDate(tonightDate(timezone));
    }
  }, [forecastQuery.dataUpdatedAt, timezone]);

  const tonightForecast = useMemo(
    () => forecast?.nights.find((night) => night.date === date),
    [forecast, date],
  );
  const forecastClock = useMemo(() => buildClock(forecast?.nights ?? []), [forecast?.nights]);

  const tz = data?.timezone ?? timezone;

  // The headline duration is whatever depth of darkness the sun actually
  // reaches, so the label has to follow it. Stockholm on the June solstice
  // bottoms out at -7.2° — captioning its 2h19m "Sun > 18° below the horizon"
  // stated something the twilight rows on the same card contradicted.
  const DARKNESS_LABELS = {
    astro: { title: "Astronomical dark", caption: "Sun > 18\u00b0 below the horizon" },
    nautical: {
      title: "Nautical dark",
      caption: "Sun > 12\u00b0 below the horizon \u2014 never reaches 18\u00b0 here tonight",
    },
    civil: {
      title: "Civil dark",
      caption: "Sun > 6\u00b0 below the horizon \u2014 never reaches 12\u00b0 here tonight",
    },
    none: { title: "No darkness", caption: "Sun stays within 6\u00b0 of the horizon all night" },
  } as const;
  const darkness = DARKNESS_LABELS[data?.deepest_darkness_reached ?? "astro"];

  const headlines = useMemo(() => {
    if (!data) {
      return {
        astronomical: DASH,
        moonless: DASH,
      };
    }
    return {
      astronomical: formatDurationHours(data.astronomical_dark_hours),
      moonless: formatDurationHours(data.moonless_dark_hours),
    };
  }, [data]);

  if (locationId == null) {
    return (
      <Typography color="text.secondary">
        Select a location above to see tonight at a glance.
      </Typography>
    );
  }

  // Cross-links from this overview into the deeper tools, carrying the
  // selected date. The Moon panel opens the Moon Altitude (Year)
  // calculator for the selected date's year (location is already shared
  // through the calculators store); the Imaging-quality panel opens the
  // Weather page pre-selected to this location + date — the Weather page
  // applies the date only when it falls inside its 8-day forecast window.
  const moonYearHref = `/calculators/moon-altitude?year=${date.slice(0, 4)}`;
  const weatherHref = `/weather?location=${locationId}&date=${date}`;

  return (
    <Stack spacing={3}>
      <Typography variant="h5">Tonight at a Glance</Typography>

      <Stack direction="row" spacing={2} alignItems="center">
        <TextField
          label="Date"
          type="date"
          size="small"
          value={date}
          onChange={(e) => {
            dateWasPicked.current = true;
            setDate(e.target.value);
          }}
          slotProps={{ inputLabel: { shrink: true } }}
        />
        {location && (
          <Typography variant="body2" color="text.secondary">
            {location.name} &middot; {tz}
          </Typography>
        )}
      </Stack>

      {/* Top row: Imaging quality first, then the combined headline
          durations panel (astro dark + dark with moon down). Both
          content-sized + equal-height. */}
      <Stack
        direction="row"
        spacing={2}
        alignItems="stretch"
        flexWrap="wrap"
        useFlexGap
      >
        {tonightForecast ? (
          <NightCard
            night={tonightForecast}
            clock={forecastClock}
            units={units}
            href={weatherHref}
            notCurrent={forecastNotCurrent}
            notCurrentLabel={forecastNotCurrent && forecast
              ? `Not current — last evaluated ${evaluatedLabel(forecast.evaluated_at, forecast.timezone)}`
              : undefined}
          />
        ) : (
          <Paper variant="outlined" sx={{ p: 2.5, minHeight: CARD_HEIGHT, width: 390, display: "flex", alignItems: "center", justifyContent: "center" }}>
            <Typography variant="body2" color="text.secondary">
              {forecast ? "No forecast data for this date — outside the 14-night forecast." : "Loading forecast…"}
            </Typography>
          </Paper>
        )}

        <Paper variant="outlined" sx={{ p: 2.5, minHeight: CARD_HEIGHT, display: "flex", flexDirection: "column" }}>
          <Typography variant="subtitle1" fontWeight={600} sx={{ mb: 2 }}>
            Darkness
          </Typography>
          <Box sx={{ flex: 1, display: "flex", alignItems: "center", mb: 2 }}>
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={4}
              alignItems="flex-start"
              divider={
                <Box
                  sx={{
                    display: { xs: "none", sm: "block" },
                    width: "1px",
                    alignSelf: "stretch",
                    bgcolor: "divider",
                  }}
                />
              }
            >
              <Box>
                <Typography variant="caption" color="text.secondary">
                  {darkness.title}
                </Typography>
                <Typography variant="h4" sx={{ fontFamily: "monospace", mt: 0.5 }}>
                  {headlines.astronomical}
                </Typography>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  // Capped so the caption wraps to a second line instead of
                  // stretching the card: the high-latitude wording is much longer
                  // than the plain "Sun > 18°" it replaces on most nights.
                  sx={{ display: "block", mt: 0.5, maxWidth: 260 }}
                >
                  {darkness.caption}
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Dark with moon down
                </Typography>
                <Typography variant="h4" sx={{ fontFamily: "monospace", mt: 0.5 }}>
                  {headlines.moonless}
                </Typography>
              </Box>
            </Stack>
          </Box>
        </Paper>

        <Paper variant="outlined" sx={{ p: 2.5, minHeight: CARD_HEIGHT, display: "flex", flexDirection: "column" }}>
          <Tooltip title="Open the Moon Altitude (Year) calculator">
            <Link
              component={RouterLink}
              to={moonYearHref}
              variant="subtitle1"
              underline="none"
              color="inherit"
              sx={{
                display: "block",
                mb: 2,
                fontWeight: 600,
                width: "fit-content",
                "&:hover": { color: "primary.main" },
              }}
            >
              Moon
            </Link>
          </Tooltip>
          <Stack
            direction={{ xs: "column", sm: "row" }}
            spacing={3}
            alignItems={{ xs: "flex-start", sm: "center" }}
            sx={{ flex: 1, mb: 2 }}
          >
            <Stack direction="row" spacing={2} alignItems="center">
              <Tooltip title="Open the Moon Altitude (Year) calculator">
                <Link
                  component={RouterLink}
                  to={moonYearHref}
                  underline="none"
                  sx={{ display: "inline-flex", lineHeight: 0, color: "inherit" }}
                >
                  <MoonPhaseIcon
                    phaseName={data?.moon_phase_name ?? "new"}
                    illuminationPct={data?.moon_illumination_pct ?? 0}
                    sx={{ fontSize: 56 }}
                  />
                </Link>
              </Tooltip>
              <Box>
                <Typography
                  variant="h6"
                  sx={{ fontFamily: "monospace", lineHeight: 1.2 }}
                >
                  {data ? `${Math.round(data.moon_illumination_pct)}%` : DASH}
                </Typography>
                <Tooltip
                  title={moonPhaseDescription(data?.moon_phase_name)}
                  placement="bottom-start"
                  arrow
                >
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    sx={{ cursor: "help", display: "inline-block" }}
                  >
                    {data?.moon_phase_name ?? DASH}
                  </Typography>
                </Tooltip>
              </Box>
            </Stack>

            <Box sx={{ display: "flex", gap: 4 }}>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Moonrise
                </Typography>
                <Typography
                  variant={data && !data.moonrise ? "body1" : "h6"}
                  sx={{ fontFamily: data?.moonrise ? "monospace" : undefined }}
                >
                  {data ? moonEvents(data).rise : DASH}
                </Typography>
              </Box>
              <Box>
                <Typography variant="caption" color="text.secondary">
                  Moonset
                </Typography>
                <Typography
                  variant={data && !data.moonset ? "body1" : "h6"}
                  sx={{ fontFamily: data?.moonset ? "monospace" : undefined }}
                >
                  {data ? moonEvents(data).set : DASH}
                </Typography>
              </Box>
            </Box>
          </Stack>
        </Paper>
      </Stack>

      {/* Evening + Morning — content-sized row, both cards hug their
          content width (no forced 50% slot) and share CARD_HEIGHT
          with the rest of the page. */}
      <Stack
        direction="row"
        spacing={2}
        alignItems="stretch"
        flexWrap="wrap"
        useFlexGap
      >
        <Paper variant="outlined" sx={{ p: 2.5, height: CARD_HEIGHT }}>
          <Typography variant="subtitle1" fontWeight={600} sx={{ mb: 2 }}>
            Evening
          </Typography>
          <Stack direction="row" spacing={3} flexWrap="wrap" useFlexGap>
            <TransitionCell label="Sunset" time={data?.sunset ?? DASH} />
            <TransitionCell
              label="Civil twilight end"
              time={data?.civil_twilight_end ?? DASH}
            />
            <TransitionCell
              label="Nautical twilight end"
              time={data?.nautical_twilight_end ?? DASH}
            />
            <TransitionCell
              label="Astronomical twilight end"
              time={data?.astronomical_twilight_end ?? DASH}
            />
          </Stack>
        </Paper>

        <Paper variant="outlined" sx={{ p: 2.5, height: CARD_HEIGHT }}>
          <Typography variant="subtitle1" fontWeight={600} sx={{ mb: 2 }}>
            Morning
          </Typography>
          <Stack direction="row" spacing={3} flexWrap="wrap" useFlexGap>
            <TransitionCell
              label="Astronomical twilight start"
              time={data?.astronomical_twilight_start ?? DASH}
            />
            <TransitionCell
              label="Nautical twilight start"
              time={data?.nautical_twilight_start ?? DASH}
            />
            <TransitionCell
              label="Civil twilight start"
              time={data?.civil_twilight_start ?? DASH}
            />
            <TransitionCell label="Sunrise" time={data?.sunrise ?? DASH} />
          </Stack>
        </Paper>
      </Stack>


      {isLoading && (
        <Typography variant="body2" color="text.secondary">
          Loading&hellip;
        </Typography>
      )}
      {error && (
        <Typography variant="body2" color="warning.main">
          {error instanceof Error ? error.message : "Failed to load tonight data"}
        </Typography>
      )}

      <CalculatorAboutSection>
        <p>
          Sunset/sunrise, twilight, moonrise, and moonset events are computed by{" "}
          <code>astropy</code> with atmospheric refraction disabled, then
          rendered in the selected location&rsquo;s timezone.
        </p>
        <p>
          <strong>Astronomical dark</strong> = total time the sun is more than
          18&deg; below the horizon during the 24-hour window. Above roughly
          48.5&deg; latitude the sun stops reaching &minus;18&deg; around
          midsummer, so this card reports the deepest darkness that
          <em>is</em> reached &mdash; nautical (&minus;12&deg;) or civil
          (&minus;6&deg;) &mdash; and retitles itself accordingly. Stockholm on
          the June solstice bottoms out at &minus;7.2&deg;.
        </p>
        <p>
          <strong>Dark with moon down</strong> = that same darkness window with
          the moon additionally below the horizon &mdash; a good proxy for
          narrowband imaging time when moon illumination is high.
        </p>
        <p>
          <strong>Imaging verdict</strong> uses this location&rsquo;s saved
          imaging rules and the same hourly forecast as the Weather page. It
          reports whether the remaining dark hours meet your cloud, precipitation,
          session, and optional wind, dew, or moon limits.
        </p>
        <p>
          At polar latitudes any individual event (e.g. sunset) may be{" "}
          <code>null</code> if it doesn&rsquo;t occur on this date; the headline
          durations still reflect the actual amount of darkness in the window.
        </p>
      </CalculatorAboutSection>
    </Stack>
  );
}

function TransitionCell({ label, time }: { label: string; time: string }) {
  return (
    <Box>
      <Typography variant="caption" color="text.secondary">
        {label}
      </Typography>
      <Typography
        variant="h6"
        sx={{ fontFamily: "monospace", lineHeight: 1.2 }}
      >
        {time}
      </Typography>
    </Box>
  );
}
