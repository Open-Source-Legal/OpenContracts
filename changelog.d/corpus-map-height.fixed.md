- **A corpus's map is visible.** The map page
  (`frontend/src/components/corpuses/CorpusMapView.tsx`) asked for 100% of its
  container's height. In the app that comes to nothing: the height
  `CorpusQueryView.tsx` declares is overridden by its own `flex: 1`. So the map was
  0 pixels high and only its title and place count showed. The page now grows and
  the map stretches. The component test had given it a fixed height; a new one gives
  it only a minimum height.
