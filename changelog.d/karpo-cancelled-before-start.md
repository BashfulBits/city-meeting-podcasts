\
- **Fixed: a Karpo execution cancelled before it started never settled.** Cloud Run gives such an
  execution no completion time, so `karpo-tick` read it as `unknown` forever and its model could not
  launch again. It now settles as cancelled.
