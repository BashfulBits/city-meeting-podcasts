### Fixed

- **Reject malformed PPTX slide metadata and validate slides after the text cap.** A declared
  slide ID without a relationship ID now rejects the package, and numeric filename order is used
  only when the presentation declares no slide IDs. Slides after the 3,000,000-character cap are
  still validated under the package budget, so malformed referenced slides reject the package
  instead of returning partial text (#3269).
