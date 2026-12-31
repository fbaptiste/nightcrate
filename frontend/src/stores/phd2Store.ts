import { create } from "zustand";
import type { ParseResponse } from "@/api/phd2";

interface Phd2State {
  activePath: string;
  pathInput: string;
  selectedIndex: number;
  parsed: ParseResponse | null;
  tab: number;
  setLoadedLog: (path: string, parsed: ParseResponse) => void;
  setPathInput: (path: string) => void;
  setSelectedIndex: (i: number) => void;
  setTab: (t: number) => void;
}

export const usePhd2Store = create<Phd2State>()((set) => ({
  activePath: "",
  pathInput: "",
  selectedIndex: 0,
  parsed: null,
  tab: 1,
  setLoadedLog: (activePath, parsed) => {
    const guiding = parsed.sections.find((s) => s.section.kind === "guiding");
    set((state) => ({
      activePath,
      parsed,
      selectedIndex: guiding?.section.index ?? parsed.sections[0]?.section.index ?? 0,
      tab: !guiding && state.tab === 2 ? 1 : state.tab,
    }));
  },
  setPathInput: (path) => set({ pathInput: path }),
  setSelectedIndex: (i) => set({ selectedIndex: i }),
  setTab: (t) => set({ tab: t }),
}));
