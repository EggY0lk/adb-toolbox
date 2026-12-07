/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ['./static/index.html','./static/speedtest.html','./static/wifi.html'],
  theme: {
    extend: {
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "Segoe UI", "sans-serif"],
      },
    },
  },
  plugins: [],
};
