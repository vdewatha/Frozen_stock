import type { Config } from "tailwindcss";
import colors from "tailwindcss/colors";

const config: Config = {
  content: ["./src/**/*.{js,ts,jsx,tsx}", "./components/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        ink: "#111827",
        panel: "#f7f8fa",
        line: "#d9dee7",
        mint: "#0f8b6f",
        coral: "#bd4b43",
        // A bare string here replaces the whole scale: bg-amber-50 and the like then produce no colour at all.
        amber: { ...colors.amber, DEFAULT: "#b87912" }
      }
    }
  },
  plugins: []
};

export default config;
