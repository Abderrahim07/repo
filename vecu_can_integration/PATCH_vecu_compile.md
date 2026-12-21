# Modification de la Lambda `vecu-compile` (6 lignes) : lancer aussi la compilation du firmware CAN

Le flux vidéo existant n'est pas modifié. On ajoute seulement un second `start_build`, protégé par un `try/except` : si le build CAN échoue à démarrer, la compilation de l'image vidéo continue comme avant.

À placer dans `lambda_handler`, juste après `build_arn = response['build']['arn']` :

```python
        # --- firmware CAN (BSW simulée) : binaire statique déposé dans S3, lu par le conteneur can-sim ---
        try:
            codebuild.start_build(
                projectName='vecu-can-firmware',
                environmentVariablesOverride=[{'name': 'PROJECT_ID', 'value': project_id, 'type': 'PLAINTEXT'}])
            print(f"[COMPILE] build CAN lancé pour {project_id}")
        except Exception as e:
            print(f"[WARN] build CAN non lancé : {e}")
```

Droit IAM à ajouter au rôle de la Lambda `vecu-compile` :

```json
{ "Effect": "Allow", "Action": "codebuild:StartBuild",
  "Resource": "arn:aws:codebuild:eu-west-3:535534157017:project/vecu-can-firmware" }
```

Sans ce droit, le `try/except` journalise « AccessDenied » et le flux vidéo continue.
