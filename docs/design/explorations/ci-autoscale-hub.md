---
type: Exploration
status: exploration
title: "Déplacer le contrôleur ci-autoscale vers le hub"
---

# Déplacer le contrôleur ci-autoscale vers le hub

## Problème

Le contrôleur `ci-autoscale` suit la charge de la CI et dimensionne les hôtes
d'agents. S'il tourne sur un hôte d'agent, son propre sort dépend de la
capacité qu'il pilote : un drain, une panne ou une mise à jour de cet hôte
interrompt le contrôle. Le hub reste allumé au repos ; y déplacer le
contrôleur dissocierait la décision de capacité de l'hôte observé.

## Intuitions

Le hub héberge déjà les rôles de gouvernance et les services lus par le
mesh. Le contrôleur pourrait y lire les mêmes signaux de charge et les mêmes
capacités déclarées, puis agir sur les hôtes par les mêmes commandes. Il
resterait un seul écrivain, avec un bail de gouvernance pour éviter deux
contrôleurs concurrents. Le passage devrait préserver l'état observé
(empreinte, blocage, dernier relevé) pour ne pas provoquer de drain ou de
réveil au basculement.

## Questions ouvertes

- Quelles données locales au contrôleur doivent suivre le déplacement, et
  lesquelles se recalculent depuis les hôtes et le canon ?
- Comment le bail du contrôleur se combine-t-il avec la gouvernance élue
  des rôles, sans créer une seconde élection ?
- Que se passe-t-il si le hub est indisponible alors que des hôtes restent
  actifs : faut-il un mode dégradé qui ne touche à rien ?
- Comment vérifier le basculement sans double pilotage pendant la
  transition ?
