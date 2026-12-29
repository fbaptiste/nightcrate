import Box from "@mui/material/Box";
import Divider from "@mui/material/Divider";
import Drawer from "@mui/material/Drawer";
import List from "@mui/material/List";
import ListItem from "@mui/material/ListItem";
import ListItemButton from "@mui/material/ListItemButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Typography from "@mui/material/Typography";
import {
  DRAWER_WIDTH_OPEN,
  HOME_ITEM,
  REORDERABLE_ITEMS,
} from "@/components/AppShell";
import { StartingPill } from "@/components/home/SectionLoading";
import { HomeSkeleton } from "@/pages/HomePage";

export function StartingView({ path }: { path: string }) {
  const items = [HOME_ITEM, ...REORDERABLE_ITEMS];

  return (
    <Box sx={{ display: "flex", height: "100dvh" }}>
      <Drawer
        variant="permanent"
        sx={{
          width: DRAWER_WIDTH_OPEN,
          flexShrink: 0,
          "& .MuiDrawer-paper": {
            width: DRAWER_WIDTH_OPEN,
            boxSizing: "border-box",
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          },
        }}
      >
        <Box sx={{ height: 28, flexShrink: 0, bgcolor: "action.hover", borderBottom: 1, borderColor: "divider" }} />
        <Box sx={{ px: 2, py: 2 }}>
          <Box sx={{ display: "flex", alignItems: "baseline", gap: 1 }}>
            <Typography variant="h6" fontWeight={600} noWrap>
              NightCrate
            </Typography>
            <Typography variant="caption" color="text.secondary" noWrap>
              v…
            </Typography>
          </Box>
          <Typography variant="caption" color="text.secondary" noWrap sx={{ display: "block", mt: -0.5 }}>
            Starting…
          </Typography>
        </Box>
        <Divider />
        <List dense sx={{ flex: "1 1 auto", minHeight: 0, overflowY: "auto" }}>
          {items.map((item) => (
            <ListItem key={item.to} disablePadding>
              <ListItemButton selected={item.to === path} sx={{ px: 1.25 }}>
                <Box sx={{ width: 20, flexShrink: 0 }} />
                <ListItemIcon sx={{ minWidth: 36 }}>{item.icon}</ListItemIcon>
                <ListItemText primary={item.label} />
              </ListItemButton>
            </ListItem>
          ))}
        </List>
      </Drawer>

      <Box component="main" sx={{ flexGrow: 1, minWidth: 0, overflow: "auto", display: "flex", flexDirection: "column" }}>
        {path === "/" ? (
          <HomeSkeleton starting />
        ) : (
          <Box sx={{ p: "30px 36px 48px" }}>
            <StartingPill />
          </Box>
        )}
      </Box>
    </Box>
  );
}
