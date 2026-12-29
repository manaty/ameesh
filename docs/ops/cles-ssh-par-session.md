# Clés SSH par session, restreintes par origine (`from=`) — #6883

Source : décision owner #211859 option a (signée, approbation #325, 11/11),
lots #6881 (rôle limité du bureau), #6882 (installation BG) et #6883 (geste
réel sur les hôtes). Cette page est le runbook de la **part préparable**
#11359 : outillage générateur/vérificateur, essai à blanc en conteneur et mode
opératoire. Le geste sur un hôte réel reste au **bureau**, sous la prise du lot
#6883 (`ameesh work claim 6883 --session <id>` avant le premier geste, puis
`ameesh work claim 6883 --check` en tête de runbook, #6877).

L'outil ne lit ni n'écrit aucun `authorized_keys` : il produit un contenu sur
la sortie standard, et le bureau l'installe après vérification. Il ne contient
ni hôte, ni adresse, ni nom de session du mesh — tout est paramètre de
configuration. Aucune clé privée n'est lue, copiée ni affichée.

## Outillage

* [`authorized-keys-sessions.py`](../../deploy/bureau/authorized-keys-sessions.py)
  — `generate` (lignes de session, ou fichier complet par phase `add`,
  `final`, `rollback`), `verify` (compare un fichier existant à la cible et
  sort 0/1 selon l'état attendu), `fingerprints` (empreintes SHA256 et
  origines, jamais les clés).
* [`authorized-keys-sessions.example.json`](../../deploy/bureau/authorized-keys-sessions.example.json)
  — exemple de configuration à recopier ; clés et adresses factices.
* [`authorized-keys-sessions-dry-run.sh`](../../deploy/bureau/authorized-keys-sessions-dry-run.sh)
  — essai à blanc reproductible dans un conteneur sshd jetable : clés
  éphémères générées pour l'essai puis détruites, aucun hôte réel.

### Format de configuration (public uniquement)

```json
{
  "sessions": [
    {"session": "session-a",
     "public_key": "ssh-ed25519 AAAA… commentaire",
     "from": ["203.0.113.10"]},
    {"session": "session-b",
     "public_key": "ssh-ed25519 AAAA… commentaire",
     "from": ["198.51.100.20", "2001:db8::20"]}
  ],
  "shared_keys": [
    "ssh-ed25519 AAAA… ancienne-cle-partagee"
  ]
}
```

* `session` : nom court (`lettres, chiffres, . _ -`, 64 caractères au plus),
  unique. Il devient le commentaire `ameesh-session:<session>`.
* `public_key` : clé publique **nue** (`type base64 [commentaire]`). Une clé
  privée, des options (`from=…` collé devant) ou un saut de ligne sont refusés.
  Une clé par session, matériaux distincts exigés.
* `from` : une adresse IP ou un réseau CIDR, ou une liste de ceux-ci ; le
  préfixe `from="…"` est toujours émis et au moins une origine est exigée.
  Les noms d'hôte, jokers et zones IPv6 sont refusés.
* `shared_keys` (optionnel) : clé(s) partagée(s) **à retirer en dernier**,
  telles qu'elles apparaissent dans l'`authorized_keys` de l'hôte (options et
  commentaire conservés pour le retour arrière). Sur un hôte qui ne l'a jamais
  portée, omettre ce champ.

Ligne produite :

```
from="203.0.113.10,198.51.100.20" ssh-ed25519 AAAA… ameesh-session:session-a
```

L'outil n'ajoute que `from="…"` : ni `restrict`, ni commande forcée, ni autre
option. Les clés et commentaires hors périmètre présents dans l'`authorized_keys`
sont conservés octet pour octet par `generate --current`.

### États du vérificateur

| État | Sens | Suite |
|---|---|---|
| `original` | aucune clé de session ; clé partagée présente (ou aucune configurée) | `generate --phase add` |
| `partial` | une partie seulement des clés de session, exactes | `generate --phase add` |
| `testing` | toutes les clés de session exactes, clé partagée encore présente | essayer chaque session depuis son origine ; `generate --phase final` seulement après les deux succès |
| `final` | toutes les clés de session exactes, clé partagée retirée | vérifier l'accès et le refus de l'ancienne clé |
| `drift` | écart : ligne de session altérée ou dupliquée, clé partagée retirée trop tôt ou partiellement, commentaire `ameesh-session:` inconnu ou illisible | examiner `verify`, corriger ou `generate --phase rollback` |

`verify --expect <état>` sort 0 seulement dans l'état demandé (`rollback` est
accepté comme alias de `original`). `generate --phase final` refuse tant que
les deux clés de session ne sont pas exactement présentes : l'ancienne clé
reste en place jusqu'à l'essai des deux nouvelles. `generate --phase rollback`
restaure la clé partagée depuis `shared_keys` et retire les clés de session.

Limite : le vérificateur contrôle la forme et l'ordre, **pas** la réussite des
connexions. Les essais d'accès et le refus de l'ancienne clé sont les étapes
humaines ci-dessous. Il ne modifie pas `sshd_config` ni ses `AuthorizedKeysFile`.

## Préparation (sans toucher aux hôtes)

1. **Une clé privée par session, sur sa machine seulement.** La clé privée ne
   quitte jamais la machine de sa session ; elle n'est ni copiée ni partagée
   entre sessions ni entre hôtes. Exemple sur la machine de la session :

   ```sh
   ssh-keygen -t ed25519 -a 100 -f "$HOME/.ssh/cle-session" -C "session-a"
   chmod 600 "$HOME/.ssh/cle-session"
   ```

   Récupérer la ligne publique (`ssh-keygen -lf` pour l'empreinte,
   `cat "$HOME/.ssh/cle-session.pub"` pour la clé publique nue).

2. **Origine observée par l'hôte cible.** Ne pas deviner l'adresse : elle est
   celle que sshd voit. Sur l'hôte, lire les connexions acceptées
   existantes :

   ```sh
   journalctl -u ssh --since '24 hours ago' --no-pager \
     | grep 'Accepted publickey' | tail -20
   # ou /var/log/auth.log selon l'hôte
   ```

   Relever l'adresse source de la session (`from <adresse>`) ; si elle est
   multiple ou dynamique, utiliser la ou les adresses/CIDR observées. Les
   adresses viennent en paramètre de configuration, jamais du script.

3. **Configuration publique** sur l'hôte (root, 0600), recopiée depuis
   l'exemple : une entrée par session (`public_key` = ligne `.pub` nue,
   `from` = adresse observée), et `shared_keys` = ligne publique de la clé
   partagée actuelle telle qu'elle est dans `/root/.ssh/authorized_keys`.
   Vérifier localement, sans rien modifier :

   ```sh
   python3 deploy/bureau/authorized-keys-sessions.py generate \
     --config /root/cles-sessions.json
   python3 deploy/bureau/authorized-keys-sessions.py fingerprints \
     --config /root/cles-sessions.json
   ```

   La sortie montre une ligne par session et les empreintes SHA256 (jamais
   les clés). Garder `/root/cles-sessions.json` au moins jusqu'à ce que le
   retour arrière ne soit plus nécessaire.

4. **Essai à blanc obligatoire** avant le premier geste sur un hôte réel :

   ```sh
   deploy/bureau/authorized-keys-sessions-dry-run.sh
   ```

   Il crée un conteneur sshd jetable et des clés éphémères, prouve les phases
   `add` (deux sessions acceptées depuis leur origine, refusées depuis une
   autre origine, clé partagée et clé tierce encore bonnes), `final` (ancienne
   clé refusée) et `rollback` (ancienne clé restaurée), puis supprime le
   conteneur et les clés. Il demande un moteur de conteneurs (`docker` ou
   `podman`), l'image `alpine:3.20` et le téléchargement d'`openssh` dans le
   conteneur ; aucune clé réelle, aucun hôte réel.

## Sur chaque hôte (geste bureau, sous prise #6883)

Les commandes sont à exécuter en root sur l'hôte cible, depuis un checkout
`ameesh` à la tête relue (`main` après fusion), avec la configuration
`/root/cles-sessions.json`. `HOST` est l'hôte cible, en paramètre.

```sh
AK=/root/.ssh/authorized_keys
CFG=/root/cles-sessions.json
OUT=/root/.ssh/authorized_keys.nouveau
BAK=/root/.ssh/authorized_keys.avant-11359
python3 deploy/bureau/authorized-keys-sessions.py --help >/dev/null
```

### 1. Lire et sauvegarder l'existant

```sh
test -f "$AK" || echo "aucun authorized_keys existant : vérifier la configuration"
cp -a "$AK" "$BAK"
python3 deploy/bureau/authorized-keys-sessions.py verify \
  --config "$CFG" --current "$AK" --expect original
```

`verify` doit répondre `état: original` (code 0). En `drift`, s'arrêter et
lire les `raisons` : ne pas installer, examiner, ou revenir à l'état original
par la sauvegarde / `--phase rollback`. La sauvegarde garde le contenu et les
droits (`cp -a`) ; ne pas écraser une sauvegarde précédente.

### 2. Phase `add` : ajouter les deux clés de session, garder l'ancienne

```sh
python3 deploy/bureau/authorized-keys-sessions.py generate \
  --config "$CFG" --current "$AK" --phase add > "$OUT"
python3 deploy/bureau/authorized-keys-sessions.py verify \
  --config "$CFG" --current "$OUT" --expect testing
diff -u "$AK" "$OUT" || true
```

Le `diff` ne doit montrer que les lignes de session ajoutées (ou remplacées) ;
les autres clés, options et commentaires sont inchangés. Installer
atomiquement, dans le même répertoire pour un `mv` atomique, en gardant les
droits et le propriétaire :

```sh
chmod --reference="$AK" "$OUT"
chown --reference="$AK" "$OUT"
mv -f "$OUT" "$AK"
python3 deploy/bureau/authorized-keys-sessions.py verify \
  --config "$CFG" --current "$AK" --expect testing
```

sshd relit `authorized_keys` à chaque connexion : aucun redémarrage n'est
nécessaire, les sessions déjà ouvertes ne sont pas coupées. Se reconnecter
ensuite depuis chaque session, **avec la clé privée de cette
session sur sa machine** (jamais déplacée) :

```sh
ssh -i "$HOME/.ssh/cle-session" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o PasswordAuthentication=no -o StrictHostKeyChecking=yes root@HOST true
```

Sur l'hôte, relever la ligne sshd de chaque succès :

```sh
journalctl -u ssh --since '5 minutes ago' --no-pager \
  | grep 'Accepted publickey' | tail -10
```

Chaque ligne doit porter l'adresse d'origine et l'empreinte
(`SHA256:…`) de la session correspondante, lue par `fingerprints`. Les deux
sessions doivent réussir **avant** de passer à `final`. La clé partagée doit
encore fonctionner (fenêtre de retour arrière) : on peut le vérifier depuis
son ancien accès ; on ne la retire pas encore.

### 3. Phase `final` : retirer la clé partagée en dernier

```sh
python3 deploy/bureau/authorized-keys-sessions.py generate \
  --config "$CFG" --current "$AK" --phase final > "$OUT"
python3 deploy/bureau/authorized-keys-sessions.py verify \
  --config "$CFG" --current "$OUT" --expect final
diff -u "$AK" "$OUT" || true
chmod --reference="$AK" "$OUT"
chown --reference="$AK" "$OUT"
mv -f "$OUT" "$AK"
python3 deploy/bureau/authorized-keys-sessions.py verify \
  --config "$CFG" --current "$AK" --expect final
```

Le `diff` ne doit retirer que la (les) ligne(s) de la clé partagée. Ensuite :

* refaire l'essai des deux sessions depuis leurs machines et relever les
  lignes `Accepted publickey … SHA256:…` par session ;
* éprouver le **refus de l'ancienne clé partagée** depuis son accès habituel
  (`ssh -i <ancienne-cle> … root@HOST true` doit échouer) et noter le code de
  retour, sans copier la clé privée ;
* vérifier qu'une clé tierce de l'hôte (hors périmètre) fonctionne toujours.

### 4. Retour arrière

* **Avant `final`** (la clé partagée est encore là) : restaurer la sauvegarde
  `cp -a "$BAK" "$AK"`, puis `verify --expect original` et vérifier que
  l'ancienne clé fonctionne ; ou `generate --phase rollback --current "$AK"`
  si `$BAK` a été perdue.
* **Après `final`** (clé partagée retirée) :

  ```sh
  python3 deploy/bureau/authorized-keys-sessions.py generate \
    --config "$CFG" --current "$AK" --phase rollback > "$OUT"
  python3 deploy/bureau/authorized-keys-sessions.py verify \
    --config "$CFG" --current "$OUT" --expect original
  diff -u "$AK" "$OUT" || true
  chmod --reference="$AK" "$OUT"
  chown --reference="$AK" "$OUT"
  mv -f "$OUT" "$AK"
  python3 deploy/bureau/authorized-keys-sessions.py verify \
    --config "$CFG" --current "$AK" --expect original
  ```

  La clé partagée revient depuis `shared_keys` de la configuration et les
  clés de session sont retirées ; vérifier que l'ancienne clé fonctionne et
  que les nouvelles sont refusées. Si l'hôte n'avait jamais porté de clé
  partagée (`shared_keys` omis), le retour arrière retire seulement les clés
  de session.

## Reçu pour #6883 et clôture

Par hôte mis à jour, consigner dans le lot #6883 :

* les empreintes SHA256 des deux clés de session et leurs origines (sortie de
  `fingerprints`) — **jamais** les clés privées ni le matériau des clés privées ;
* la liste des hôtes mis à jour et la date de l'opération ;
* l'essai d'accès réussi par session depuis sa machine ;
* l'extrait sshd montrant l'empreinte par session
  (`Accepted publickey for root from … SHA256:…`) ;
* la preuve du retrait de l'ancienne clé partagée (tentative refusée) ;
* le chemin de la sauvegarde `authorized_keys.avant-11359` et la possibilité
  de retour arrière encore ouverte ou fermée.

Si les cartes d'hôtes du canon listent les clés autorisées, les mettre à jour
dans le même geste (parent #6883) ; l'outil ne lit ni ne modifie le canon.

## Limites, dites franchement

* `from=` filtre l'adresse source vue par sshd ; une adresse qui change (NAT,
  egress) demande une mise à jour de la configuration et un nouveau `add`
  (le vérificateur signale la ligne de session modifiée). Ce runbook ne
  couvre pas une rotation d'adresses en masse.
* L'outil ne teste pas les connexions et ne prouve pas que les essais ont eu
  lieu : il garantit qu'une clé partagée ne peut pas être retirée tant que
  les deux clés de session ne sont pas présentes et exactes, et que le retour
  arrière restaure la clé partagée.
* Aucune option `restrict`/commande forcée n'est ajoutée : les autres gardes
  de l'hôte (sshd, sudoers, droits Unix) restent seules responsables du
  périmètre des commandes.
* L'essai à blanc utilise la boucle locale (`127.0.0.1`/`127.0.0.2`) pour
  prouver le filtrage d'origine par un vrai sshd ; il ne remplace pas les
  essais réels depuis les machines des sessions.
