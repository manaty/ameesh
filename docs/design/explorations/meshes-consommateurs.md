---
type: Exploration
status: exploration
title: "Meshes consommateurs : API versionnée de planification multi-hôte et contrôle de compatibilité"
---

# Meshes consommateurs : API versionnée de planification multi-hôte et contrôle de compatibilité

Fiche ouverte sur la demande d'un mesh consommateur (#11780). Elle compare
les attendus de cette demande à ce qu'ameesh livre déjà, et dit ce qui
manque. Elle ne propose ni découpage ni calendrier : une API publique pour
d'autres meshes est une conception nouvelle, qui demande une décision de
l'owner (canon §4).

## Problème

Un mesh consommateur a recopié dans un prototype local sept modules de
planification (`roadmap_capacity`, `roadmap_dispatch`,
`roadmap_followthrough`, `roadmap_health`, `roadmap_inquiry`,
`roadmap_recovery`, `roadmap_trame`). Son pilote en tient des copies qui
divergent. Sur la même suite, le prototype passe 70 tests sur 70 ; les
copies du pilote en passent 62, avec 2 échecs et 6 erreurs. Les écarts
portent sur les signatures (`questions(marker=…)`, `dispatch(coordinator=…)`,
`delivered(prefix=…)`) et sur des conventions de lot et de fin de réponse
codées en dur. Aucune de ces copies n'est publiée. Aucune n'est donc une
dépendance acceptable.

Aujourd'hui, la seule surface qu'un consommateur peut épingler est le
paquet `ameesh` publié sur un tag de manaty/ameesh. Ce paquet n'annonce
pas ses capacités. Il ne déclare pas non plus quelles fonctions sont un
contrat pour l'extérieur et lesquelles sont internes.

## Existant, attendu par attendu

| Attendu | Déjà livré | Manque |
|---|---|---|
| Consommer une API livrée et versionnée | paquet publié, tags signés, `ameesh migrate --dry-run` (`ameesh-migrate-dry-run/1`), schémas JSON publiés (`docs/schemas/`), lectures `--json` versionnées (`ameesh-reservations/1`…) | aucune surface Python déclarée publique ; aucun document de capacités du paquet (`ameesh capabilities --json` ou équivalent) |
| Adaptateur de marqueurs et de coordinateur par projet | fiches du canon (`Agent`, `Placement`, `Host`) déclarent rôles, hôtes et admission ; conventions de lot portées par le canon du mesh | pas de fiche d'adaptateur pour un mesh consommateur (marqueurs de question, coordinateur, préfixes de livraison) |
| Identifier paquet, version et capacités, refuser avant attribution | `harness_versions` (version des harnais par hôte), `versions` (versions publiées), doctor | la version du paquet `ameesh` chargé par un consommateur n'est pas comparée à une exigence déclarée ; pas de refus avant attribution sur incompatibilité |
| Vérifier la distribution chargée avec les mêmes tests | suites du dépôt ; contrats dorés (`tests/dore/`) | pas de suite de conformité empaquetée qu'un consommateur lance contre le paquet installé |
| Répartir selon capacités, CPU, mémoire, disque, fraîcheur | `placement` (fail closed), `host_capabilities`, `capacity_guard` (état frais de l'hôte prêteur), `capacity` (fournisseur enfichable), `host_idle`, `election` (disponibilité, disponibilité à prendre un rôle) | rien de structurel ; reste à exposer ces décisions au consommateur |
| Réservations par hôte, poste réservé laissé libre, motif visible | `host_holds` (arrêt voulu, motif, fin obligatoire), `slot_reservations` de `max_agents` (#5601), `account_reservations`, `pod_admission` | à vérifier : une reprise (`reprise`), un contrôle natif et une désignation de relecteur passent-ils tous par la même admission, sans la contourner ? Le cas reproductible (un poste à un créneau, un autre à zéro) n'a pas de test dédié |
| Deux candidats ne prennent pas le même dernier créneau | réservation transactionnelle des créneaux de destination à la relève (`host_handoffs`, comptage sous transaction), bail des rôles élus (époque = jeton de garde), `admission_lock` | à vérifier : la réclamation ordinaire d'un agent sur `max_agents` est-elle sérialisée comme la relève ? Un test concurrent sur le dernier créneau manque |
| Enchaînement découverte → décision → réalisation → revue indépendante → validation, preuves liées à la révision | cycle des lots (`milestone`, gel sur SHA, relecteurs désignés par famille, verdicts liés au SHA lu, `review_finding`) | ce cycle est interne au mesh ameesh ; un consommateur ne peut pas l'appeler comme une bibliothèque |
| Pas de double départ après reprise | `reprise` (session reprise ou nouvelle, déterministe), baux des agents | à vérifier du point de vue du consommateur |
| Rapport de revue mal formé renvoyé une fois ; corrections bornées | verdicts structurés, constats B liés à un SHA, correction du relecteur au premier tour (canon §2, `review_correction`) | pas de règle « un seul renvoi » pour un rapport mal formé ; la borne des corrections n'est pas codée comme « nouveau défaut sur code nouveau » |
| Oracles propres au projet restent chez le consommateur | — | à garantir par la forme de l'API (points d'extension, pas d'oracle dans ameesh) |

## Intuitions

- Le point de raccordement reste le paquet publié, épinglé sur un tag. On
  n'ajoute pas de dépôt ni de branche à suivre.
- Une déclaration de capacités, lisible à l'exécution, rendrait le contrôle
  de compatibilité déterministe. Elle donnerait le schéma, la version et la
  liste des capacités, et le consommateur la comparerait à ses exigences
  avant toute attribution.
- Les attendus de placement et de réservation sont surtout déjà couverts.
  Il manque deux tests de contrat, le dernier créneau concurrent et le
  contournement par reprise ou revue, plutôt qu'un module nouveau.
- Les sept modules du prototype mélangent ce qui relève d'ameesh (capacité,
  répartition, reprise) et ce qui relève du consommateur (Trame, conventions
  de réponse). Les reprendre tels quels ferait entrer des conventions d'un
  client dans ameesh (canon §7).

## Questions ouvertes

- Quelle surface rendre publique : des commandes `--json` versionnées, un
  module Python stable, ou les deux ?
- Une suite de conformité empaquetée doit-elle faire partie du paquet ou
  être publiée à côté ?
- L'adaptateur d'un mesh consommateur est-il une nouvelle fiche du canon, ou
  une extension de la fiche `Project` ?
- Faut-il borner le renvoi d'un rapport mal formé dans le cœur de la
  relecture d'ameesh, ou seulement dans l'API offerte aux consommateurs ?
