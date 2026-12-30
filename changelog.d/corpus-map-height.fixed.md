- **A corpus's map is visible again.** The map page
  (`frontend/src/components/corpuses/CorpusMapView.tsx`) asked for 100% of a height
  that no ancestor in the app defines, so the map was 0 pixels high and only its
  title and place count showed. The page now grows and the map stretches. The
  component test had given it a fixed height; a new one mirrors the app's layout.
