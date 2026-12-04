// The macOS installer is published as its own release, never marked Latest (Latest belongs to the
// Linux and Windows installers, and their updaters read it). GitHub has no "latest macOS" address, so
// the current macOS release is named here, and only here. Update it when a newer macOS release is
// published; the rendered-HTML test holds its shape.
export const macosRelease = {
  version: "0.3564",
  url: "https://github.com/CORPUSfm/CORPUSfm/releases/tag/macos-v0.3564",
} as const;
