fix: strip resize query controls to get original city logo files

Image URLs with width, height, or crop query controls now produce a variant
without those controls. Small and resized logo candidates use the original
higher-resolution file from the same site when it is available.
