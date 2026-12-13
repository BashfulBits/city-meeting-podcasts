# Locator split evaluation (review/65 section 8)

Scored offline from frozen results. Criterion 5 (human spot check on real over-cap packets) is not computed here.

- U: valid 12/12, recall 78.9% (86/109), seam n/a% of 0, false-anchor 0.9%, wrong-anchor 20.4%
- S4: valid 12/12, recall 82.6% (90/109), seam 50.0% of 4, false-anchor 21.1%, wrong-anchor 19.6%
  - vs U: 3.7 pts (95% -3.5 to 11.3); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': False, '4_false_anchor': True}
- D4: valid 12/12, recall 81.7% (89/109), seam n/a% of 0, false-anchor 14.6%, wrong-anchor 20.5%
  - vs U: 2.8 pts (95% -3.8 to 10.7); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': None, '4_false_anchor': True}
- S4+Vc: valid 12/12, recall 81.7% (89/109), seam 50.0% of 4, false-anchor 21.1%, wrong-anchor 20.5%
  - vs U: 2.8 pts (95% -5.2 to 10.7); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': False, '4_false_anchor': True}
- S4+Ac: valid 12/12, recall 79.8% (87/109), seam 50.0% of 4, false-anchor 21.1%, wrong-anchor 19.4%
  - vs U: 0.9 pts (95% -7.1 to 9.3); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': False, '4_false_anchor': True}
- D4+Vc: valid 12/12, recall 83.5% (91/109), seam n/a% of 0, false-anchor 14.6%, wrong-anchor 18.8%
  - vs U: 4.6 pts (95% -1.3 to 11.4); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': None, '4_false_anchor': True}
- D4+Ac: valid 12/12, recall 81.7% (89/109), seam n/a% of 0, false-anchor 14.6%, wrong-anchor 19.1%
  - vs U: 2.8 pts (95% -4.7 to 10.3); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': None, '4_false_anchor': True}
- D4+A: valid 12/12, recall 83.5% (91/109), seam n/a% of 0, false-anchor 14.6%, wrong-anchor 18.8%
  - vs U: 4.6 pts (95% -1.3 to 11.4); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': None, '4_false_anchor': True}
- D4+V: valid 12/12, recall 83.5% (91/109), seam n/a% of 0, false-anchor 14.6%, wrong-anchor 19.5%
  - vs U: 4.6 pts (95% -1.3 to 11.4); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': None, '4_false_anchor': True}
- S4+A: valid 12/12, recall 79.8% (87/109), seam 50.0% of 4, false-anchor 21.1%, wrong-anchor 18.7%
  - vs U: 0.9 pts (95% -5.1 to 8.7); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': False, '4_false_anchor': True}
- S4+V: valid 12/12, recall 82.6% (90/109), seam 50.0% of 4, false-anchor 21.1%, wrong-anchor 19.6%
  - vs U: 3.7 pts (95% -3.5 to 11.3); pass bar {'1_validity_all': True, '2_non_inferior': True, '3_seam': False, '4_false_anchor': True}
