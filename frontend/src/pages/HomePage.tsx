import { useQuery } from "@tanstack/react-query";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { fetchHome } from "@/api/home";
import { FortnightForecast } from "@/components/home/FortnightForecast";
import { LatestAndYear } from "@/components/home/LatestAndYear";
import { RecentProjects } from "@/components/home/RecentProjects";
import { StageOverview } from "@/components/home/StageOverview";
import { SummaryPanels } from "@/components/home/SummaryPanels";
import { SectionLoading, StartingPill } from "@/components/home/SectionLoading";
import { formatDate } from "@/lib/home";
import { todayIso } from "@/lib/startup";

function SectionHeading({ children }: { children: React.ReactNode }) {
  return (
    <Typography component="h2" sx={{ fontSize: 16, fontWeight: 600 }}>
      {children}
    </Typography>
  );
}

export function HomeSkeleton({ starting = false }: { starting?: boolean }) {
  return (
    <Box sx={{ p: "30px 36px 48px", minWidth: 0 }}>
      <Box sx={{ maxWidth: 1180 }}>
        <Typography sx={{ color: "text.secondary", fontSize: 14, mb: "6px" }}>
          {formatDate(todayIso(), {
            weekday: "long",
            day: "numeric",
            month: "long",
          })}
        </Typography>
        <Typography component="h1" sx={{ m: 0, fontSize: 28, lineHeight: 1.22, fontWeight: 600, letterSpacing: "-0.012em" }}>
          Projects
        </Typography>
        {starting && (
          <Box sx={{ mt: "18px" }}>
            <StartingPill />
          </Box>
        )}
        <SectionLoading label="Loading projects…" />

        <Box component="section" sx={{ mt: "34px" }}>
          <SectionHeading>Recent projects</SectionHeading>
          <SectionLoading />
        </Box>
        <Box component="section" sx={{ mt: "34px" }}>
          <SectionHeading>The next two weeks</SectionHeading>
          <SectionLoading />
        </Box>
        <Box sx={{ display: "grid", gridTemplateColumns: "1fr", gap: "28px", mt: "34px", "@media (min-width: 1000px)": { gridTemplateColumns: "minmax(0, 1.35fr) minmax(0, 1fr)" } }}>
          <Box component="section">
            <SectionHeading>Latest picture</SectionHeading>
            <SectionLoading />
          </Box>
          <Box component="section">
            <SectionHeading>The last 12 months</SectionHeading>
            <SectionLoading />
          </Box>
        </Box>
        <Box sx={{ display: "grid", gridTemplateColumns: "1fr", gap: "28px", mt: "40px", "@media (min-width: 1000px)": { gridTemplateColumns: "repeat(2, minmax(0, 1fr))" } }}>
          <Box component="section">
            <SectionHeading>Rigs</SectionHeading>
            <SectionLoading />
          </Box>
          <Box component="section">
            <SectionHeading>Locations</SectionHeading>
            <SectionLoading />
          </Box>
        </Box>
      </Box>
    </Box>
  );
}

export function HomePage() {
  const home = useQuery({
    queryKey: ["home"],
    queryFn: fetchHome,
    staleTime: 0,
  });

  if (home.isPending) {
    return <HomeSkeleton />;
  }

  if (home.isError) {
    return (
      <Box sx={{ p: "30px 36px" }}>
        <Alert severity="error">Couldn't load Home.</Alert>
      </Box>
    );
  }

  const summary = home.data;
  return (
    <Box sx={{ p: "30px 36px 48px", minWidth: 0 }}>
      <Box sx={{ maxWidth: 1180 }}>
        <Typography sx={{ color: "text.secondary", fontSize: 14, mb: "6px" }}>
          {formatDate(summary.today, {
            weekday: "long",
            day: "numeric",
            month: "long",
          })}
        </Typography>
        <Typography component="h1" sx={{ m: 0, fontSize: 28, lineHeight: 1.22, fontWeight: 600, letterSpacing: "-0.012em" }}>
          Projects
          <Typography component="span" sx={{ ml: "10px", color: "text.secondary", fontSize: 16, fontWeight: 400, letterSpacing: 0 }}>
            {summary.total_projects} in all
          </Typography>
        </Typography>
        <StageOverview stages={summary.stages} total={summary.total_projects} />
        <RecentProjects projects={summary.recent} workspaceKey={summary.workspace_key} />
        <FortnightForecast locations={summary.forecast_locations} />
        <LatestAndYear
          picture={summary.latest_picture}
          year={summary.year}
          workspaceKey={summary.workspace_key}
        />
        <SummaryPanels rigs={summary.rigs} locations={summary.locations} />
      </Box>
    </Box>
  );
}
