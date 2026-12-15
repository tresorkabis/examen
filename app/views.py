from app.models import UserRole, get_user_role
from collections import OrderedDict, defaultdict
from decimal import Decimal
from difflib import SequenceMatcher
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LogoutView as DjangoLogoutView
from django.core.exceptions import PermissionDenied
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import ValidationError
from django.core.cache import cache
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db import transaction
from django.forms import modelformset_factory
from django.http import HttpResponseNotAllowed
from django.db.models import Count, F, Min, Max, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponseRedirect
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.urls import reverse, reverse_lazy
from django.utils.text import slugify
from django.views.generic import (ListView, CreateView, UpdateView, DeleteView,
                                  DetailView, View)
from django.contrib.auth.mixins import AccessMixin
from django.core.exceptions import PermissionDenied


class RoleRequiredMixin(AccessMixin):
    """Restriction d'accès selon le rôle (`UserProfile.role`).

    Utilisez-le sur les vues qui nécessitent un rôle précis, par exemple
    ``role_required_fields = {'admin': 'admin'}`` ou un ensemble de rôles
    autorisés.
    """

    # Rôles autorisés (par défaut : administrateur uniquement)
    allowed_roles = ['admin']

    def dispatch(self, request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            return self.handle_no_permission()
        role = get_user_role(user)
        if role is None or role not in self.allowed_roles:
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)


class ApplicationLogoutView(DjangoLogoutView):
    http_method_names = ['get', 'post', 'options']

    def get(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        return render(request, 'registration/logout_confirm.html')



from django.contrib.messages.views import SuccessMessageMixin
from django.db import models
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse_lazy

from .forms import (PromotionForm, FiliereForm, MentionForm, EnseignantForm, EtudiantForm, CoursForm,
                    SessionForm, ExamenForm, InscriptionComposantesForm,
                    InscriptionMoyenneForm,
                    ExcelImportForm,
                    EnseignantUserForm,
                    ProfilForm,
                    CotationProjetTutoreForm)
from django.contrib.auth.models import User
from .models import (Etudiant, Cours, Session, Enseignant, Promotion, Filiere,
                     Mention, Examen,
                     Inscription, Grille, GrilleUE, GrilleEtudiant, GrilleNote,
                     HistoriquePromotion, CotationProjetTutore, Attestation,
                     UserProfile, UserRole, get_user_role,
                     generate_numero_etudiant)
from .excel_import import (import_etudiants_excel, import_enseignants_excel,
                          import_cours_excel, import_grille_excel)


def enseignant_connecte(request):
    """Fiche enseignant liée au compte, ou None si le compte n'est pas enseignant."""
    try:
        return request.user.enseignant
    except (AttributeError, Enseignant.DoesNotExist):
        return None


def utilisateur_est_enseignant(request):
    return (request.user.is_authenticated
            and enseignant_connecte(request) is not None
            and get_user_role(request.user) not in
            (UserRole.ADMIN, UserRole.GESTIONNAIRE))


def refuser_enseignant(request):
    """Empêche un compte enseignant d'utiliser une route réservée au personnel."""
    if utilisateur_est_enseignant(request):
        raise PermissionDenied


def cours_accessible_par_enseignant(queryset, request):
    """Restreint un queryset de cours aux cours du titulaire connecté."""
    if utilisateur_est_enseignant(request):
        enseignant = enseignant_connecte(request)
        return queryset.filter(enseignant=enseignant) if enseignant else queryset.none()
    return queryset


def promotion_accessible_par_enseignant(queryset, request):
    if utilisateur_est_enseignant(request):
        enseignant = enseignant_connecte(request)
        return queryset.filter(cours__enseignant=enseignant).distinct() if enseignant else queryset.none()
    return queryset


def examen_accessible_par_enseignant(queryset, request):
    if utilisateur_est_enseignant(request):
        enseignant = enseignant_connecte(request)
        return queryset.filter(cours__enseignant=enseignant) if enseignant else queryset.none()
    return queryset


def etudiant_accessible_par_enseignant(queryset, request):
    if utilisateur_est_enseignant(request):
        enseignant = enseignant_connecte(request)
        return queryset.filter(promotion__cours__enseignant=enseignant).distinct() if enseignant else queryset.none()
    return queryset


def _calcul_compteurs(session):
    """Compteurs du tableau de bord, liés à la session en cours.

    Si une session active (est_active) existe, les compteurs (étudiants,
    cours, enseignants, promotions, examens) ne concernent que cette session ;
    sinon ils représentent les totaux globaux de la base de données.
    """
    if session is None:
        return {
            'total_etudiants': Etudiant.objects.count(),
            'total_cours': Cours.objects.count(),
            'total_sessions': Session.objects.count(),
            'total_enseignants': Enseignant.objects.count(),
            'total_promotions': Promotion.objects.count(),
            'total_examens': Examen.objects.count(),
        }
    return {
        'total_etudiants': (Etudiant.objects
                            .filter(inscriptions__examen__session=session)
                            .distinct().count()),
        'total_cours': (Cours.objects
                        .filter(examens__session=session).distinct().count()),
        'total_sessions': 1,
        'total_enseignants': (Enseignant.objects
                              .filter(cours__examens__session=session)
                              .distinct().count()),
        'total_promotions': (Promotion.objects
                             .filter(cours__examens__session=session)
                             .distinct().count()),
        'total_examens': Examen.objects.filter(session=session).count(),
    }


def _compteurs_tableau_de_bord(session):
    """Compteurs mis en cache 60 s (une entrée par session ou « global »).

    La clé unique « dashboard_compteurs » contient un dictionnaire
    {clé de session : compteurs} ; les signaux la suppriment en entier
    à chaque écriture sur les modèles concernés.
    """
    cle_session = session.pk if session else 'global'
    par_cle = cache.get('dashboard_compteurs')
    if par_cle is None:
        par_cle = {}
    if cle_session not in par_cle:
        par_cle[cle_session] = _calcul_compteurs(session)
        cache.set('dashboard_compteurs', par_cle, 60)
    return par_cle[cle_session]


def dashboard(request):
    """Tableau de bord : statistiques liées à la session en cours.

    La session active (est_active) restreint les compteurs ; « Prochains
    examens » reste global (planification) et « Sessions récentes » montre
    les dernières sessions, la session en cours y étant signalée.

    Règle enseignant : un enseignant ne voit la session en cours que s'il a
    au moins un examen programmé dans cette session. Dans le cas contraire,
    la session active est masquée pour lui (aucun badge, aucune session
    listée).
    """
    session_active = Session.objects.filter(est_active=True).first()
    enseignant = enseignant_connecte(request)
    is_teacher = utilisateur_est_enseignant(request)

    # Règle : un enseignant ne voit la session en cours que s'il y a un examen
    enseignant_a_examen_session_active = False
    if is_teacher and session_active:
        enseignant_a_examen_session_active = Examen.objects.filter(
            session=session_active, cours__enseignant=enseignant
        ).exists()

    if is_teacher and not enseignant_a_examen_session_active:
        session_active = None  # Masqué pour cet enseignant

    if is_teacher:
        compteurs = {
            'total_cours': (
                Cours.objects.filter(enseignant=enseignant).distinct().count()
            ),
            'total_etudiants': (
                Etudiant.objects
                .filter(inscriptions__examen__cours__enseignant=enseignant)
                .filter(inscriptions__examen__session=session_active)
                .distinct().count()
            ) if session_active else 0,
            'examens_a_noter': (
                Examen.objects.filter(
                    cours__enseignant=enseignant, session=session_active, est_note=False
                ).count()
            ) if session_active else 0,
            'total_enseignants': 1,
            'total_promotions': (
                Promotion.objects.filter(cours__enseignant=enseignant).distinct().count()
            ),
            'total_examens': (
                Examen.objects.filter(
                    cours__enseignant=enseignant, session=session_active
                ).count()
            ) if session_active else 0,
        }
        prochains = (
            Examen.objects
            .select_related('cours__promotion', 'cours__enseignant', 'session')
            .filter(date_examen__gte=timezone.now(), cours__enseignant=enseignant)
            .order_by('date_examen')[:5]
        )
    else:
        compteurs = _compteurs_tableau_de_bord(session_active)
        prochains = (
            Examen.objects
            .select_related('cours__promotion', 'cours__enseignant', 'session')
            .filter(date_examen__gte=timezone.now())
            .order_by('date_examen')[:5]
        )

    if is_teacher:
        if enseignant_a_examen_session_active and session_active:
            dernieres_sessions = [session_active]
        else:
            dernieres_sessions = []
    else:
        sessions_qs = Session.objects.order_by('-date_debut')
        dernieres_sessions = sessions_qs[:3]
    context = {
        **compteurs,
        'prochains_examens': prochains,
        'dernieres_sessions': dernieres_sessions,
        'session_active': session_active,
        'is_teacher': is_teacher,
        'enseignant': enseignant,
    }
    if is_teacher:
        context['cours_enseignes'] = (
            Cours.objects.filter(enseignant=enseignant)
            .select_related('promotion')
            .order_by('-pk')[:5])
    return render(request, 'app/dashboard.html', context)


class SafePaginationMixin:
    """Si « ?page=N » est hors bornes, redirige vers la dernière page valide.

    Django lève normalement une 404 pour une page inexistante (ex. « ?page=8 »
    alors qu'il n'y a que 5 pages — lien périmé, favori, ancienne pagination).
    Ce mixin transforme cette 404 en redirection vers la dernière page,
    en conservant les éventuels autres paramètres GET de la requête.
    """

    def get(self, request, *args, **kwargs):
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            page_arg = request.GET.get(self.page_kwarg)
            queryset = self.get_queryset()
            page_size = self.get_paginate_by(queryset)
            # Ce n'est pas une 404 de pagination : on la propage telle quelle.
            if page_arg is None or not page_size:
                raise
            paginator = self.get_paginator(queryset, page_size)
            if paginator.num_pages < 1:
                raise
            try:
                requested = int(page_arg)
            except ValueError:
                requested = 1
            target = min(max(requested, 1), paginator.num_pages)
            query = request.GET.copy()
            query[self.page_kwarg] = target
            return HttpResponseRedirect(f"{request.path}?{query.urlencode()}")


    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Conserve les paramètres GET (filtres…) dans les liens de pagination
        params = self.request.GET.copy()
        params.pop(self.page_kwarg, None)
        context['qs'] = f"&{params.urlencode()}" if params else ""
        return context


class DeleteMessageMixin:
    """Affiche un message de confirmation après une suppression.

    En Django 6, DeleteView passe par FormMixin : le POST appelle form_valid()
    (et non delete()), c'est donc là qu'il faut accrocher le message.
    """
    success_message = None

    def form_valid(self, form):
        response = super().form_valid(form)
        if self.success_message:
            messages.success(self.request, self.success_message % {"object": self.object})
        return response


# --- PALMARES ---
class PalmaresView(ListView):
    """Palmares des étudiants : classement incluant les étudiants actuels et anciens."""
    
    template_name = "app/palmares.html"
    context_object_name = "palmares"
    paginate_by = 50
    
    def get_queryset(self):
        """Récupère les meilleures performances de chaque étudiant à travers l'historique."""
        # Paramètres de filtre
        search = self.request.GET.get('q', '').strip()
        promo_pk = self.request.GET.get('promotion', '').strip()
        annee = self.request.GET.get('annee', '').strip()
        rang_max = self.request.GET.get('rang_max', '').strip()
        moyenne_min = self.request.GET.get('moyenne_min', '').strip()
        tri = self.request.GET.get('tri', '').strip()

        # Chaque grille importée est une pièce de résultats et peut alimenter
        # le palmarès même si elle provient d'une ancienne cohorte dont aucune
        # fiche Etudiant n'existe encore. Les lignes archivées conservent leur
        # nom et leurs résultats dans GrilleEtudiant.
        queryset = GrilleEtudiant.objects.all()
        if search:
            queryset = queryset.filter(
                Q(etudiant__noms__icontains=search) |
                Q(etudiant__numero_etudiant__icontains=search) |
                Q(noms__icontains=search),
            )

        # Filtre par promotion
        if promo_pk.isdigit():
            queryset = queryset.filter(grille__promotion__pk=promo_pk)

        # Filtre par année académique de la grille
        if annee:
            queryset = queryset.filter(grille__annee_academique=annee)

        # Filtre par top N (rang des lignes affichées)
        if rang_max.isdigit():
            queryset = queryset.filter(rang__lte=int(rang_max))

        # Filtre par moyenne minimale
        if moyenne_min:
            try:
                moyenne_min_val = Decimal(moyenne_min)
                queryset = queryset.filter(
                    moyenne__isnull=False,
                    moyenne__gte=moyenne_min_val,
                )
            except Exception:
                pass

        # Sous-requête pour obtenir la meilleure performance (meilleur rang)
        # de chaque étudiant à travers l'historique des grilles. On groupe par
        # étudiant (lié ou non) : les lignes archivées (sans fiche) sont gardées
        # avec leur nom lu dans le fichier (`noms`).
        meilleures_performances = (
            queryset
            .values('etudiant_id', 'noms')
            .annotate(
                meilleur_rang=Min('rang'),
                meilleure_moyenne=Max('moyenne'),
                nom=F('noms'),
                numero=F('etudiant__numero_etudiant'),
                # Ligne représentative du groupe : sert de point d'entrée au
                # détail des lignes archivées (sans fiche étudiant, donc sans
                # « Voir l'étudiant »). Min('id') suffit : la page de détail
                # liste toutes les années portant le même nom.
                ligne_id=Min('id'),
            )
        )
        if tri == 'nom':
            meilleures_performances = meilleures_performances.order_by('nom')
        else:
            # Tri par défaut : meilleur rang, puis meilleure moyenne
            meilleures_performances = meilleures_performances.order_by(
                'meilleur_rang', '-meilleure_moyenne'
            )

        # Ajouter les performances filtrées (sans le rang global affiché)
        palmares_list = []
        for perf in meilleures_performances:
            palmares_list.append(perf)

        return palmares_list
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = "Palmares des Étudiants"
        # Valeurs des filtres pour pré-remplir le formulaire
        context['filtre_q'] = self.request.GET.get('q', '').strip()
        context['filtre_promotion'] = self.request.GET.get('promotion', '').strip()
        context['filtre_annee'] = self.request.GET.get('annee', '').strip()
        context['filtre_rang_max'] = self.request.GET.get('rang_max', '').strip()
        context['filtre_moyenne_min'] = self.request.GET.get('moyenne_min', '').strip()
        context['tri'] = self.request.GET.get('tri', '').strip()
        # Liste des promotions (avec effectifs) pour le <select>
        context['promotions'] = (
            Promotion.objects
            .filter(etudiants__isnull=False)
            .distinct()
            .annotate(nb_etudiants_total=Count('etudiants', distinct=True))
            .order_by('nom')
        )
        # Liste des années académiques disponibles dans l'historique des grilles
        # (.order_by() vide le Meta ordering ['-importe_le'] qui, ajouté au
        # SELECT DISTINCT, ferait apparaître chaque grille en doublon.)
        context['annees'] = sorted(
            Grille.objects
            .exclude(annee_academique='')
            .order_by()
            .values_list('annee_academique', flat=True)
            .distinct()
        )
        return context


def palmares_ligne(request, pk):
    """Détail d'une ligne du palmarès : relevé d'une grille archivée.

    Le palmarès regroupe les résultats par étudiant ; une ligne sans fiche
    (cohorte d'une année antérieure dont les fiches n'existent plus) n'a
    aucun lien vers une fiche étudiant. Cette vue donne accès, depuis le
    palmarès, au relevé complet de la ligne : synthèse délibérée (rang,
    moyenne, décision, crédits) et notes par UE.

    `pk` est la ligne de grille d'une des années de l'étudiant ; le relevé
    affiché est celui de cette année, et un sélecteur liste les autres
    années portant le même nom (même cohorte archivée). Si la ligne est en
    fait rattachée à une fiche, on redirige vers la fiche de l'étudiant :
    elle offre le même relevé, enrichie de l'identité et de l'inscription.
    """
    ligne = get_object_or_404(
        GrilleEtudiant.objects.select_related(
            'grille', 'grille__promotion', 'grille__session'),
        pk=pk,
    )
    if ligne.etudiant_id:
        return redirect('etudiant_detail', pk=ligne.etudiant_id)

    # Toutes les lignes archivées du même nom (une par année de grille) :
    # c'est l'historique complet de la cohorte, réparti sur les promotions
    # qui ont importé ce fichier.
    autres_lignes = list(
        GrilleEtudiant.objects
        .filter(etudiant__isnull=True, noms=ligne.noms)
        .select_related('grille', 'grille__promotion', 'grille__session')
        .order_by('grille__annee_academique', 'grille__id')
    )

    # Sélection par ?grille= (comme sur la fiche étudiant) ; par défaut la
    # ligne d'entrée, ou la plus récente si elle n'appartient plus à la
    # liste (cas d'une ligne rattachée depuis).
    select = request.GET.get('grille')
    selection = next(
        (l for l in autres_lignes if str(l.grille_id) == select), None)
    if selection is None:
        selection = next(
            (l for l in autres_lignes if l.pk == ligne.pk), ligne)

    # Relevé : une ligne par UE, notes indexées — même construction que la
    # fiche étudiant (une requête par collection, pas une par cellule).
    ues = list(selection.grille.ues.order_by('semestre', 'ordre', 'intitule'))
    notes_map = {
        n.ue_id: n for n in
        GrilleNote.objects.filter(ligne=selection).select_related('ue')
    }
    relevé = []
    for ue in ues:
        relevé.append({'ue': ue, 'note': notes_map.get(ue.pk)})

    # Relevé groupé par semestre : une colonne par semestre, comme la
    # fiche étudiant (S1 et S2 côte à côte). Crédits validés = crédits
    # des UE acquises (note >= 10), sur le total des crédits listés.
    semestres = []
    for numéro in sorted({item['ue'].semestre for item in relevé}):
        items = [item for item in relevé
                 if item['ue'].semestre == numéro]
        semestres.append({
            'numero': numéro,
            'items': items,
            'credits_total': sum(item['ue'].credits for item in items),
            'credits_valides': sum(
                item['ue'].credits for item in items
                if item['note'] and item['note'].est_validee),
        })

    nb_ues_validees = sum(
        1 for item in relevé if item['note'] and item['note'].est_validee)
    nb_ues_non_notees = sum(
        1 for item in relevé
        if item['note'] is None or not item['note'].est_notee)

    return render(request, 'app/palmares_ligne.html', {
        'ligne': ligne,
        'selection': selection,
        'autres_lignes': autres_lignes,
        'releve': relevé,
        'semestres': semestres,
        'nb_ues_validees': nb_ues_validees,
        'nb_ues_non_notees': nb_ues_non_notees,
    })


def palmares_ligne_creer_fiche(request, pk):
    """Crée une fiche Etudiant à partir d'une ligne de palmarès archivée.

    La ligne `GrilleEtudiant` (pk) n'a pas de fiche liée. Cette vue permet de
    créer la fiche `Etudiant` (choix de la promotion cible, ex. « Bachelier »),
    puis de rattacher la ligne à cette fiche. Une fois créée, la page de
    palmarès redirige automatiquement vers la fiche étudiant.
    """
    ligne = get_object_or_404(
        GrilleEtudiant.objects.select_related('grille__promotion'), pk=pk
    )
    if ligne.etudiant_id:
        messages.warning(
            request,
            'Cette ligne est déjà rattachée à une fiche étudiant.'
        )
        return redirect('etudiant_detail', pk=ligne.etudiant_id)

    if request.method == 'POST':
        form = EtudiantForm(request.POST)
        if form.is_valid():
            etudiant = form.save()
            ligne.etudiant = etudiant
            ligne.save(update_fields=['etudiant'])
            messages.success(
                request,
                f'Fiche créée pour {etudiant.noms} (n° {etudiant.numero_etudiant}) '
                f'et rattachée à la ligne d\'archivage.'
            )
            return redirect('etudiant_detail', pk=etudiant.pk)
    else:
        form = EtudiantForm(initial={
            'noms': ligne.noms,
            'promotion': ligne.grille.promotion,
        })

    return render(request, 'app/palmares_ligne_creer_fiche.html', {
        'form': form,
        'ligne': ligne,
    })


# --- CRUD ETUDIANT ---
class EtudiantListView(ListView):
    """Étudiants : cartes des promotions, puis liste d'une promotion au clic.

    Sans paramètre : grille de cartes (une par promotion non vide, avec
    effectifs annotés — sans charger aucun étudiant). Avec
    « ?promotion=<pk> » : liste paginée (50/page) des étudiants de cette
    promotion. Une recherche « ?q= » filtre les étudiants par nom /
    numéro / email et n'affiche que les promotions concernées.
    """
    model = Promotion
    template_name = "app/etudiant_list.html"
    context_object_name = "promotions"
    ETUDIANTS_PAR_PAGE = 50

    def get_queryset(self):
        enseignant = enseignant_connecte(self.request)
        is_teacher = utilisateur_est_enseignant(self.request)
        q = self.request.GET.get('q', '').strip()
        promo_pk = self.request.GET.get('promotion', '').strip()
        if q:
            # Recherche en base (indexée) : ne charge que les promotions
            # ayant au moins un étudiant correspondant. Si une promotion est
            # sélectionnée, on restreint la recherche à celle-ci.
            filtres = (Q(etudiants__noms__icontains=q)
                       | Q(etudiants__numero_etudiant__icontains=q)
                       | Q(etudiants__email__icontains=q))
            qs = Promotion.objects.filter(filtres)
            if is_teacher:
                qs = promotion_accessible_par_enseignant(qs, self.request)
            if promo_pk.isdigit():
                qs = qs.filter(pk=int(promo_pk))
            return (qs
                    .distinct()
                    .prefetch_related(Prefetch(
                        'etudiants',
                        queryset=Etudiant.objects.filter(
                            Q(noms__icontains=q)
                            | Q(numero_etudiant__icontains=q)
                            | Q(email__icontains=q))
                        .order_by('noms')))
                    .annotate(nb_etudiants_total=Count('etudiants', distinct=True),
                              nb_cours=Count('cours', distinct=True))
                    .order_by('nom'))
        if self.request.GET.get('toutes') == '1':
            # Cartes seules : compteurs annotés, aucun étudiant chargé.
            qs = (Promotion.objects
                    .annotate(nb_etudiants_total=Count('etudiants', distinct=True),
                              nb_cours=Count('cours', distinct=True))
                    .order_by('nom'))
            return promotion_accessible_par_enseignant(qs, self.request)
        # Par défaut : seules les promotions non vides (EXISTS, sans tout charger).
        qs = (Promotion.objects
                .filter(etudiants__isnull=False)
                .distinct()
                .annotate(nb_etudiants_total=Count('etudiants', distinct=True),
                          nb_cours=Count('cours', distinct=True))
                .order_by('nom'))
        return promotion_accessible_par_enseignant(qs, self.request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        q = self.request.GET.get('q', '').strip()
        promo_pk = self.request.GET.get('promotion', '').strip()
        groups = list(context['promotions'])
        if q:
            for promotion in groups:
                # Déjà filtré/trié en base via le Prefetch du get_queryset.
                promotion.filtered_etudiants = list(promotion.etudiants.all())
                # Nombre de résultats dans cette carte lors d'une recherche.
                promotion.nb_match = len(promotion.filtered_etudiants)
        else:
            for promotion in groups:
                promotion.filtered_etudiants = []
                promotion.nb_match = 0
        context['groups'] = groups
        context['q'] = q
        context['toutes'] = self.request.GET.get('toutes') == '1'
        context['nb_etudiants_trouves'] = sum(p.nb_match for p in groups) if q else 0
        context['promotion_param'] = promo_pk
        # Promotion sélectionnée au clic : liste paginée (50/page),
        # sans recharger les autres promotions.
        promotion_active = None
        page_obj = None
        if promo_pk.isdigit():
            promo_id = int(promo_pk)
            promotion_active = next(
                (p for p in groups if p.pk == promo_id), None)
            if promotion_active is None:
                promotion_active = (
                    promotion_accessible_par_enseignant(
                    Promotion.objects.filter(pk=promo_id), self.request)
                    .annotate(nb_etudiants_total=Count('etudiants', distinct=True),
                              nb_cours=Count('cours', distinct=True))
                    .first())
            if promotion_active is not None:
                qs_etudiants = etudiant_accessible_par_enseignant(
                    Etudiant.objects.filter(promotion_id=promo_id), self.request)
                if q:
                    qs_etudiants = qs_etudiants.filter(
                        Q(noms__icontains=q)
                        | Q(numero_etudiant__icontains=q)
                        | Q(email__icontains=q))
                qs_etudiants = (qs_etudiants
                                .select_related('promotion')
                                .order_by('noms'))
                paginator = Paginator(qs_etudiants, self.ETUDIANTS_PAR_PAGE)
                page_obj = self._page_obj(paginator)
                promotion_active.filtered_etudiants = list(page_obj.object_list)
                promotion_active.nb_match = paginator.count if q else 0
                if q:
                    context['nb_etudiants_trouves'] = paginator.count
        context['promotion_active'] = promotion_active
        context['promotions_destination'] = promotion_accessible_par_enseignant(
            Promotion.objects
            .exclude(pk=promotion_active.pk if promotion_active else None)
            .order_by('nom'), self.request)
        context['page_obj'] = page_obj
        # Conserve les paramètres GET (filtres…) dans les liens de pagination.
        params = self.request.GET.copy()
        params.pop('page', None)
        context['qs'] = f"&{params.urlencode()}" if params else ""
        return context

    def post(self, request, *args, **kwargs):
        """Change la promotion des étudiants sélectionnés (staff uniquement)."""
        if not request.user.is_staff or utilisateur_est_enseignant(request):
            raise PermissionDenied
        source_pk = (request.GET.get('promotion')
                     or request.POST.get('promotion_source', '').strip())
        if not source_pk or not source_pk.isdigit():
            messages.error(request, "Promotion source introuvable.")
            return redirect('etudiant_list')
        source_pk = int(source_pk)

        destination_pk = request.POST.get('nouvelle_promotion', '').strip()
        etudiant_pks = request.POST.getlist('etudiants')
        if not etudiant_pks:
            messages.warning(request, "Aucun étudiant sélectionné.")
            return redirect(f"{reverse('etudiant_list')}?promotion={source_pk}")
        if not destination_pk.isdigit():
            messages.error(request, "Promotion de destination invalide.")
            return redirect(f"{reverse('etudiant_list')}?promotion={source_pk}")
        destination_pk = int(destination_pk)
        if source_pk == destination_pk:
            messages.warning(
                request,
                "La promotion de destination est identique à l'originale.")
            return redirect(f"{reverse('etudiant_list')}?promotion={source_pk}")

        source = get_object_or_404(Promotion, pk=source_pk)
        destination = get_object_or_404(Promotion, pk=destination_pk)

        etudiants = Etudiant.objects.filter(
            pk__in=etudiant_pks, promotion_id=source_pk)
        count = 0
        with transaction.atomic():
            for etudiant in etudiants:
                etudiant.promotion = destination
                etudiant.save()  # save() clôture/ouvre les étapes d'HistoriquePromotion
                count += 1

        suffixe = '' if count == 1 else 's'
        messages.success(
            request,
            f"{count} étudiant{suffixe} passé{suffixe} de « {source.nom} » "
            f"vers « {destination.nom} »."
        )
        return redirect(f"{reverse('etudiant_list')}?promotion={destination_pk}")

    def _page_obj(self, paginator):
        """Page demandée, rabattue sur la dernière page valide si hors bornes."""
        page_arg = self.request.GET.get('page')
        try:
            return paginator.page(page_arg or 1)
        except (PageNotAnInteger, EmptyPage):
            return paginator.page(paginator.num_pages or 1)


class EtudiantCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Etudiant
    form_class = EtudiantForm
    template_name = "app/etudiant_form.html"
    success_url = reverse_lazy("etudiant_list")
    success_message = "L'étudiant « %(noms)s » a été créé avec succès."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        """Pré-sélectionne la promotion via « ?promotion=<pk> » (bouton + d'une carte)."""
        initial = super().get_initial()
        promo = self.request.GET.get('promotion')
        if promo and promo.isdigit() and Promotion.objects.filter(pk=promo).exists():
            initial['promotion'] = int(promo)
        return initial


class EtudiantUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Etudiant
    form_class = EtudiantForm
    template_name = "app/etudiant_form.html"
    success_url = reverse_lazy("etudiant_list")
    success_message = "L'étudiant « %(noms)s » a été modifié."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class EtudiantDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Etudiant
    template_name = "app/etudiant_confirm_delete.html"
    success_url = reverse_lazy("etudiant_list")
    success_message = "L'étudiant « %(object)s » a été supprimé."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return etudiant_accessible_par_enseignant(super().get_queryset(), self.request)


def _ues_a_reprendre(grille_lignes):
    """UE à reprendre dans toutes les grilles de l'étudiant.

    Une UE est « à reprendre » quand elle n'est pas acquise : note sous le
    seuil de validation (< 10, `GrilleNote.est_validee`) **ou** case vide
    (UE non notée). C'est la règle du fichier lui-même, dont la colonne
    « Nbre UE à reprendre » vaut `toutes les UE − UE acquises` : les
    matières non évaluées y sont déjà comptées comme à repasser.

    `grille_lignes` porte toutes les grilles fréquentées par l'étudiant —
    promotion courante comme années antérieures — l'agrégation couvre donc
    toutes ses promotions. Chaque UE d'une grille porte une ligne de note,
    même vide (créée à l'import) : c'est par elle que les UE non notées
    sont retrouvées.

    Retourne une liste triée de la grille la plus récente à la plus ancienne
    : {'grille', 'ligne', 'ues' (notes échouées ou non notées), 'credits'}.
    """
    notes_par_ligne = {}
    for note in (GrilleNote.objects
                 .filter(ligne__in=[ligne.pk for ligne in grille_lignes])
                 .select_related('ue', 'ligne__grille__promotion')):
        if note.est_validee:
            continue
        notes_par_ligne.setdefault(note.ligne_id, []).append(note)

    resultat = []
    for ligne in grille_lignes:      # déjà trié : plus récent d'abord
        echouees = notes_par_ligne.get(ligne.pk, [])
        if not echouees:
            continue
        echouees.sort(key=lambda n: (n.ue.semestre or 0, n.ue.ordre or 0,
                                     n.ue.intitule))
        resultat.append({
            'grille': ligne.grille,
            'ligne': ligne,
            'ues': echouees,
            'credits': sum(n.ue.credits for n in echouees),
        })
    return resultat


def _note_ue_proche(slug, disponibles):
    """Note de l'UE dont l'intitulé est le plus proche de `slug`.

    Troisième niveau de rapprochement examen → UE, pour les intitulés que
    l'import n'a pas alignés (coquilles et abréviations, ex. « Protocole et
    ethiquette » pour « Protocole et étiquette »). Un candidat n'est retenu
    que si son ratio de ressemblance est élevé (≥ 0,8) et s'il domine
    nettement le second : un rapprochement erroné afficherait une fausse
    note. Les intitulés courts sont écartés, trop peu significatifs.

    L'UE retenue est retirée de `disponibles` (elle est consommée) et sa
    note renvoyée ; `None` si aucun candidat n'est sûr.
    """
    if len(slug) < 6:
        return None
    scores = sorted(
        ((SequenceMatcher(None, slug, s).ratio(), s)
         for s in disponibles if len(s) >= 6),
        reverse=True)
    if not scores or scores[0][0] < 0.8:
        return None
    if len(scores) > 1 and scores[1][0] >= scores[0][0] - 0.05:
        return None  # deux UE aussi plausibles : on ne devine pas
    return disponibles.pop(scores[0][1])


class EtudiantDetailView(DetailView):
    """Fiche détaillée d'un étudiant : inscriptions, notes et examens."""

    model = Etudiant
    template_name = "app/etudiant_detail.html"
    context_object_name = "etudiant"

    def get_queryset(self):
        return etudiant_accessible_par_enseignant(super().get_queryset(), self.request)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        etudiant = self.object

        # --- Relevé de grille de délibération (si la promotion possède une
        # grille importée) : une ligne par UE avec la note /20, crédits,
        # semestre et statut de validité, puis la synthèse délibérée.
        grille_lignes = list(
            GrilleEtudiant.objects
            .select_related('grille', 'grille__promotion', 'grille__session')
            .filter(etudiant=etudiant)
            .order_by('-grille__annee_academique', '-grille__id'))

        # Dernière promotion L3 de l'étudiant (via ses grilles archivées,
        # triées de la plus récente à la plus ancienne). Elle remplace le
        # libellé de la promotion administrative actuelle (ex. « Bachelier
        # LTS ») dans l'affichage du parcours de l'étudiant.
        derniere_promotion_l3 = None
        for ligne in grille_lignes:
            if ligne.grille.promotion.est_l3:
                derniere_promotion_l3 = ligne.grille.promotion
                break


        selected_grille_id = self.request.GET.get('grille')
        grille_ligne = None
        if selected_grille_id and selected_grille_id.isdigit():
            grille_ligne = next(
                (l for l in grille_lignes if l.grille_id == int(selected_grille_id)),
                None
            )
        if grille_ligne is None and grille_lignes:
            grille_ligne = grille_lignes[0]

        grille_ues_notes = []
        s1_notes = []
        s2_notes = []
        s1_credits_total = 0
        s2_credits_total = 0
        s1_credits_valides = 0
        s2_credits_valides = 0
        nb_ues_validees = 0
        nb_ues_echouees = 0
        nb_ues_non_notees = 0
        ues = []
        notes_map = {}

        if grille_ligne is not None:
            ues = list(grille_ligne.grille.ues.order_by(
                'semestre', 'ordre', 'intitule'))
            notes_map = {
                n.ue_id: n for n in
                GrilleNote.objects.filter(ligne=grille_ligne)
                .select_related('ue')
            }
            for ue in ues:
                note_obj = notes_map.get(ue.pk)
                item = {'ue': ue, 'note': note_obj}
                grille_ues_notes.append(item)
                if ue.semestre == 1:
                    s1_notes.append(item)
                    s1_credits_total += ue.credits
                    if note_obj and note_obj.est_validee:
                        s1_credits_valides += ue.credits
                else:
                    s2_notes.append(item)
                    s2_credits_total += ue.credits
                    if note_obj and note_obj.est_validee:
                        s2_credits_valides += ue.credits

                if note_obj and note_obj.est_validee:
                    nb_ues_validees += 1
                elif note_obj and note_obj.note is not None:
                    nb_ues_echouees += 1
                else:
                    nb_ues_non_notees += 1

        # --- Moyennes par examen : une ligne par fiche de cotation, la
        # seule valeur affichée étant la moyenne délibérée dans la grille
        # sélectionnée (la délibération fait foi — les composantes
        # interro/TP/examen et le détail de session ne sont pas affichés).
        # Rapprochement examen → UE, par ordre de confiance :
        #   1. `GrilleUE.cours` (lien posé à l'import et par la commande
        #      `aligner_cours_grille`) ;
        #   2. intitulé identique (accents et ponctuation ignorés) ;
        #   3. intitulé très proche (coquilles et abréviations d'import,
        #      ex. « Protocole et ethiquette » pour « Protocole et étiquette »),
        #      réservé à un candidat unique — un « — » vaut mieux qu'une
        #      fausse note.
        # Une UE rattachée à un examen n'est jamais réattribuée à un autre :
        # le pool d'UE s'épuise à chaque examen.
        inscriptions = list(
            etudiant.inscriptions
            .select_related('examen__cours', 'examen__session')
            .filter(examen__session__est_active=True)
            .order_by('examen__date_examen', 'examen_id'))

        notes_par_cours = {}     # niveau 1 : lien direct `GrilleUE.cours`
        notes_par_intitule = {}  # niveau 2 : intitulé identique
        for ue in ues:
            note_obj = notes_map.get(ue.pk)
            note = note_obj.note if note_obj else None
            ue_slug = slugify(ue.intitule)
            if ue.cours_id:
                notes_par_cours.setdefault(ue.cours_id, (note, ue_slug))
            notes_par_intitule.setdefault(ue_slug, note)

        # Pool d'UE encore offertes au rapprochement : une UE consommée
        # (lien, intitulé ou similarité) n'est jamais réattribuée, un même
        # cours garde la même note pour toutes ses sessions.
        disponibles = dict(notes_par_intitule)
        notes_cours_cache = {}
        examens = []
        for ins in inscriptions:
            cours = ins.examen.cours
            if cours.pk not in notes_cours_cache:
                slug = slugify(cours.nom)
                liee = notes_par_cours.get(cours.pk)
                if liee is not None:
                    # Lien `cours` : la bonne UE, fût-elle non notée.
                    moyenne, ue_slug = liee
                    disponibles.pop(ue_slug, None)
                elif slug in disponibles:
                    moyenne = disponibles.pop(slug)  # intitulé identique
                else:
                    moyenne = _note_ue_proche(slug, disponibles)
                notes_cours_cache[cours.pk] = moyenne
            examens.append({'inscription': ins,
                            'moyenne': notes_cours_cache[cours.pk]})
        # Nombre de fiches de cotation (titre de la section « Fiches de
        # cotation & Examens enregistrés »).
        nb_examens = len(examens)

        # --- Parcours de l'étudiant : une étape par année fréquentée. C'est
        # ici que les étudiants de L2 et de L3 retrouvent l'historique de
        # leurs années antérieures (promotion, année, crédits, décision et
        # moyenne délibérées), renseigné à l'import de chaque grille.
        lignes_par_grille = {ligne.grille_id: ligne for ligne in grille_lignes}
        # Une année **passée** dont les résultats n'ont jamais été importés
        # n'est pas affichée : réduite à des tirets, elle ne dirait rien. C'est
        # le cas des années dont la pièce délibérée n'a pas été archivée — la
        # grille a pu être supprimée (`grille` est en SET_NULL, l'étape
        # survit) ou n'a jamais été importée. L'étape reste en base pour la
        # mémoire du parcours, elle ne se montre juste pas.
        # L'année en cours, elle, reste visible même sans délibération :
        # c'est celle que l'étudiant suit actuellement.
        # Une seule année peut être « en cours ». Le tri du modèle
        # (`-annee_academique`) place l'année la plus récente en tête des
        # étapes ouvertes de la promotion courante : c'est elle, et elle
        # seule, qui porte le badge. Sans cette sélection, deux étapes sans
        # `date_fin` pour la même promotion — un doublon d'historique, par
        # exemple une étape rattachée à une année déjà close et sans grille —
        # afficheraient deux fois « Année en cours » et feraient apparaître
        # une année impossible (l'étudiant y figurait déjà avec sa grille).
        # Le candidat retenu sans délibération reste visible : c'est l'année
        # suivie dont les résultats ne sont pas encore importés.
        etapes = list(HistoriquePromotion.objects
                      .filter(etudiant=etudiant)
                      .select_related('promotion', 'grille'))
        candidats = [e for e in etapes
                     if e.promotion_id == etudiant.promotion_id
                     and e.date_fin is None]
        etape_courante = candidats[0] if candidats else None

        parcours = []
        for etape in etapes:
            est_courante = (etape_courante is not None
                            and etape.pk == etape_courante.pk)
            ligne = lignes_par_grille.get(etape.grille_id)
            if ligne is None and not est_courante:
                continue
            parcours.append({
                'etape': etape,
                'ligne': ligne,
                'est_courante': est_courante,
            })

        # --- UE à reprendre : consolidé sur TOUTES les grilles de
        # l'étudiant (promotion courante et années antérieures) — c'est ce
        # que la délibération exige de repasser pour obtenir son année.
        ues_a_reprendre = _ues_a_reprendre(grille_lignes)

        # --- Cotation du projet tutoré (défense L3) : la fiche étudiant
        # n'en affiche le raccourci que pour les promotions L3 — ou dès
        # qu'une fiche existe (elle reste accessible si l'étudiant change
        # de promotion).
        cotation_tutore = (CotationProjetTutore.objects
                           .filter(etudiant=etudiant)
                           .select_related('etudiant', 'directeur',
                                           'lecteur1', 'lecteur2').first())

        ctx.update({
            'nb_examens': nb_examens,
            'examens': examens,
            'parcours': parcours,
            'grille_ligne': grille_ligne,
            'grille_lignes': grille_lignes,
            'grille_ues_notes': grille_ues_notes,
            's1_notes': s1_notes,
            's2_notes': s2_notes,
            's1_credits_total': s1_credits_total,
            's2_credits_total': s2_credits_total,
            's1_credits_valides': s1_credits_valides,
            's2_credits_valides': s2_credits_valides,
            'nb_ues_validees': nb_ues_validees,
            'nb_ues_echouees': nb_ues_echouees,
            'nb_ues_non_notees': nb_ues_non_notees,
            'ues_a_reprendre': ues_a_reprendre,
            'nb_ues_a_reprendre': sum(len(e['ues']) for e in ues_a_reprendre),
            'nb_credits_a_reprendre': sum(e['credits'] for e in ues_a_reprendre),
            'cotation_tutore': cotation_tutore,
            'est_l3': etudiant.promotion.est_l3,
            'derniere_promotion_l3': derniere_promotion_l3,
        })
        return ctx


def etudiant_releve_global(request, pk):
    """Relevé global : toutes les années du parcours, une page par année.

    Un étudiant de L3 imprime d'un seul tenant son relevé L3 + L2 + L1 ;
    un étudiant de L2, L2 + L1. Le document s'ouvre sur une synthèse
    globale (une ligne par année, cumul des crédits et moyenne pondérée),
    puis chaque année occupe sa propre page à l'impression, avec sa
    synthèse délibérée et ses notes par semestre — même cadre officiel
    (en-tête, signature) que le relevé annuel de la fiche.

    Les années sont ordonnées de la plus récente à la plus ancienne (L3
    d'abord). Seules les lignes de grille existantes sont imprimées : une
    année antérieure sans résultats archivés n'a rien à détailler, comme
    sur la carte « Parcours ». L'année en cours sans délibération est
    rappelée dans la synthèse (« résultats non importés ») — et seulement
    si sa promotion n'a aucun résultat, pour ne pas contredire une section
    déjà imprimée.

    La moyenne pondérée n'est qu'un indicateur de parcours : la
    délibération de chaque année reste seule fait foi.
    """
    etudiant = get_object_or_404(
        Etudiant.objects.select_related('promotion'), pk=pk)

    # On exclude les promotions de type Bachelier du relevé global
    # (seules les licences/masteres sont concernées par ce relevé)
    exclusion_noms = ['Bachelier LCF', 'Bachelier LSI', 'Bachelier LTS']
    
    grille_lignes = list(
        GrilleEtudiant.objects
        .select_related('grille', 'grille__promotion')
        .filter(etudiant=etudiant)
        .exclude(grille__promotion__nom__in=exclusion_noms)
        .order_by('-grille__annee_academique', '-grille__id'))
    # Dernière promotion L3 de l'étudiant (pour l'affichage du libellé de
    # promotion dans le relevé global).
    derniere_promotion_l3 = None
    for ligne in grille_lignes:
        if ligne.grille.promotion.est_l3:
            derniere_promotion_l3 = ligne.grille.promotion
            break

    # Une requête par collection (UE et notes), pas une par année : les
    # résultats sont indexés en mémoire, comme sur la fiche étudiant.
    ues_par_grille = defaultdict(list)
    for ue in (GrilleUE.objects
               .filter(grille_id__in=[l.grille_id for l in grille_lignes])
               .order_by('grille_id', 'semestre', 'ordre', 'intitule')):
        ues_par_grille[ue.grille_id].append(ue)
    notes_par_ligne = defaultdict(dict)
    for note in (GrilleNote.objects
                 .filter(ligne_id__in=[l.pk for l in grille_lignes])
                 .select_related('ue')):
        notes_par_ligne[note.ligne_id][note.ue_id] = note

    annees = []
    for ligne in grille_lignes:
        notes_map = notes_par_ligne[ligne.pk]
        items = [{'ue': ue, 'note': notes_map.get(ue.pk)}
                 for ue in ues_par_grille[ligne.grille_id]]
        # Relevé groupé par semestre : S1 et S2 côte à côte. Crédits
        # validés = crédits des UE acquises (note >= 10).
        semestres = []
        for numéro in sorted({item['ue'].semestre for item in items}):
            du_semestre = [i for i in items if i['ue'].semestre == numéro]
            semestres.append({
                'numero': numéro,
                'items': du_semestre,
                'credits_total': sum(i['ue'].credits for i in du_semestre),
                'credits_valides': sum(
                    i['ue'].credits for i in du_semestre
                    if i['note'] and i['note'].est_validee),
            })
        annees.append({
            'ligne': ligne,
            'grille': ligne.grille,
            'semestres': semestres,
            'nb_ues': len(items),
            'nb_ues_validees': sum(
                1 for i in items if i['note'] and i['note'].est_validee),
        })

    # --- Cumuls de parcours : crédits sur toutes les années, et moyenne
    # pondérée par les crédits exigés (indicative). Une année sans moyenne
    # ou sans crédits est exclue du calcul plutôt que comptée pour zéro.
    credits_valides = sum(a['ligne'].credits_total for a in annees)
    credits_exiges = sum(a['grille'].total_credits for a in annees)
    ponderes = [(a['ligne'], a['grille']) for a in annees
                if a['ligne'].moyenne is not None
                and a['grille'].total_credits]
    poids = sum(g.total_credits for _, g in ponderes)
    moyenne_globale = None
    if poids:
        moyenne_globale = (
            sum(l.moyenne * g.total_credits for l, g in ponderes) / poids
        ).quantize(Decimal('0.01'))

    # Période couverte : « 2023-2024 à 2025-2026 » (années normalisées).
    libelles = sorted(
        {_libelle_annee(a['grille'].annee_academique)
         for a in annees if a['grille'].annee_academique},
        key=_cle_annee)
    if len(libelles) > 1:
        periode = f"{libelles[0]} à {libelles[-1]}"
    elif libelles:
        periode = libelles[0]
    else:
        periode = None

    # Année en cours sans résultats : étape active de la promotion actuelle,
    # affichée seulement si cette promotion n'a aucune ligne de grille.
    promotions_avec_resultats = {a['grille'].promotion_id for a in annees}
    etape_courante = None
    if etudiant.promotion_id not in promotions_avec_resultats:
        etape_courante = next(
            iter(HistoriquePromotion.objects
                 .filter(etudiant=etudiant,
                         promotion_id=etudiant.promotion_id,
                         date_fin__isnull=True)
                 .select_related('promotion')),
            None)

    # Nom du secrétaire académique pour la signature : valeur officielle
    # identique à l'attestation PDF (Prof. EMMANUEL MUSUYI MUKADI).
    secretaire_nom = 'Prof. EMMANUEL MUSUYI MUKADI'

    return render(request, 'app/etudiant_releve_global.html', {
        'etudiant': etudiant,
        'annees': annees,
        'nb_annees': len(annees),
        'credits_valides': credits_valides,
        'credits_exiges': credits_exiges,
        'moyenne_globale': moyenne_globale,
        'periode': periode,
        'etape_courante': etape_courante,
        'derniere_promotion_l3': derniere_promotion_l3,
        'est_bachelier': etudiant.promotion.nom.startswith('Bachelier') if etudiant.promotion else False,
        'secretaire_nom': secretaire_nom,
    })


# --- CRUD PROMOTION ---
class PromotionListView(SafePaginationMixin, ListView):
    model = Promotion
    template_name = "app/promotion_list.html"
    context_object_name = "promotions"
    paginate_by = 25

    def get_queryset(self):
        queryset = (Promotion.objects
                .annotate(
                    nb_etudiants=Count('etudiants', distinct=True),
                    nb_cours=Count('cours', distinct=True),
                    nb_enseignants=Count('cours__enseignant', distinct=True),
                )
                .order_by('nom'))
        return promotion_accessible_par_enseignant(queryset, self.request)


class PromotionDetailView(DetailView):
    """Fiche détaillée d'une promotion : effectif, cours et enseignants."""
    model = Promotion
    template_name = "app/promotion_detail.html"
    context_object_name = "promotion"

    def get_queryset(self):
        return promotion_accessible_par_enseignant(super().get_queryset(), self.request)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        promotion = self.object
        cours = (promotion.cours
                 .select_related('enseignant')
                 .order_by('nom'))
        cours = cours_accessible_par_enseignant(cours, self.request)
        etudiants = list(promotion.etudiants.order_by('noms'))

        # --- Antécédents : étapes de parcours antérieures à cette promotion.
        # Les promotions de L2 et de L3 affichent ainsi, pour chaque étudiant,
        # les années déjà suivies (promotion, année, décision, moyenne) —
        # l'étape est renseignée automatiquement à l'import de chaque grille.
        etapes = list(HistoriquePromotion.objects
                      .filter(etudiant__promotion=promotion)
                      .exclude(promotion=promotion)
                      .select_related('promotion', 'grille')
                      .order_by('etudiant_id', '-annee_academique'))
        ids_grilles = {etape.grille_id for etape in etapes if etape.grille_id}
        lignes = {
            (ligne.grille_id, ligne.etudiant_id): ligne
            for ligne in GrilleEtudiant.objects.filter(
                etudiant__promotion=promotion, grille_id__in=ids_grilles)
        }
        antecedents = {}
        for etape in etapes:
            ligne = lignes.get((etape.grille_id, etape.etudiant_id))
            if ligne is None:
                # Année sans résultats importés : elle resterait réduite à
                # des tirets, comme sur la fiche de l'étudiant — non affichée.
                continue
            antecedents.setdefault(etape.etudiant_id, []).append({
                'etape': etape,
                'ligne': ligne,
            })
        for etudiant in etudiants:
            etudiant.antecedents = antecedents.get(etudiant.pk, [])
        nb_avec_antecedents = sum(1 for e in etudiants if e.antecedents)

        # Enseignants intervenant dans cette promotion : requête ORM triée,
        # avec le nombre de cours dispensés par chacun.
        enseignants = (Enseignant.objects
                       .filter(cours__promotion=promotion)
                       .annotate(nb_cours=Count('cours',
                                                filter=Q(cours__promotion=promotion),
                                                distinct=True))
                       .order_by('noms'))
        nb_noted = Inscription.objects.filter(
            etudiant__promotion=promotion).count()

        # --- Grilles de délibération de la promotion : une par année. C'est
        # ici qu'on les consulte (aperçu plein écran) et qu'on les importe ou
        # les retire, sans dépendre d'une session (le rattachement à une
        # session est facultatif à l'import).
        grilles_qs = (Grille.objects
                      .filter(promotion=promotion)
                      .select_related('session')
                      .annotate(nb_ue=Count('ues', distinct=True),
                                nb_etudiants=Count('lignes', distinct=True))
                      .order_by('-annee_academique', '-importe_le'))
        grilles = [] if utilisateur_est_enseignant(self.request) else list(grilles_qs)

        ctx.update({
            'cours': cours,
            'etudiants': etudiants,
            'nb_avec_antecedents': nb_avec_antecedents,
            'enseignants': enseignants,
            'nb_inscriptions': nb_noted,
            'grilles': grilles,
            'nb_grilles': len(grilles),
        })
        return ctx


class PromotionCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Promotion
    form_class = PromotionForm
    template_name = "app/promotion_form.html"
    success_url = reverse_lazy("promotion_list")
    success_message = "La promotion « %(nom)s » a été créée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class PromotionUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Promotion
    form_class = PromotionForm
    template_name = "app/promotion_form.html"
    success_url = reverse_lazy("promotion_list")
    success_message = "La promotion « %(nom)s » a été modifiée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class PromotionDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Promotion
    template_name = "app/promotion_confirm_delete.html"
    success_url = reverse_lazy("promotion_list")
    success_message = "La promotion « %(object)s » a été supprimée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


# --- CRUD FILIÈRE ET MENTION ---
class FiliereListView(LoginRequiredMixin, SafePaginationMixin, ListView):
    model = Filiere
    template_name = "app/filiere_list.html"
    context_object_name = "filieres"
    paginate_by = 25

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return Filiere.objects.annotate(
            nb_mentions=Count('mentions', distinct=True)
        ).order_by('nom')


class FiliereDetailView(LoginRequiredMixin, DetailView):
    model = Filiere
    template_name = "app/filiere_detail.html"
    context_object_name = "filiere"

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return super().get_queryset().annotate(
            nb_mentions=Count('mentions', distinct=True),
            nb_promotions=Count(
                'mentions__promotions',
                filter=~Q(mentions__promotions__nom__istartswith='Bachelier'),
                distinct=True),
            nb_etudiants=Count(
                'mentions__promotions__etudiants',
                filter=~Q(mentions__promotions__nom__istartswith='Bachelier'),
                distinct=True),
            nb_cours=Count(
                'mentions__promotions__cours',
                filter=~Q(mentions__promotions__nom__istartswith='Bachelier'),
                distinct=True),
            nb_enseignants=Count(
                'mentions__promotions__cours__enseignant',
                filter=~Q(mentions__promotions__nom__istartswith='Bachelier'),
                distinct=True),
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['mentions'] = (self.object.mentions
                           .annotate(nb_promotions=Count(
                               'promotions',
                               filter=~Q(promotions__nom__istartswith='Bachelier'),
                               distinct=True))
                           .prefetch_related(Prefetch(
                               'promotions',
                               queryset=Promotion.objects
                               .exclude(nom__istartswith='Bachelier')
                               .order_by('nom')))
                           .order_by('nom'))
        return ctx


class FiliereCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Filiere
    form_class = FiliereForm
    template_name = "app/filiere_form.html"
    success_url = reverse_lazy("filiere_list")
    success_message = "La filière « %(nom)s » a été créée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class FiliereUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Filiere
    form_class = FiliereForm
    template_name = "app/filiere_form.html"
    success_url = reverse_lazy("filiere_list")
    success_message = "La filière « %(nom)s » a été modifiée."


class FiliereDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Filiere
    template_name = "app/filiere_confirm_delete.html"
    success_url = reverse_lazy("filiere_list")
    success_message = "La filière « %(object)s » a été supprimée."


class MentionListView(LoginRequiredMixin, SafePaginationMixin, ListView):
    model = Mention
    template_name = "app/mention_list.html"
    context_object_name = "mentions"
    paginate_by = 25

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (Mention.objects.select_related('filiere')
                .annotate(nb_promotions=Count(
                    'promotions',
                    filter=~Q(promotions__nom__istartswith='Bachelier'),
                    distinct=True))
                .order_by('filiere__nom', 'nom'))


class MentionDetailView(LoginRequiredMixin, DetailView):
    model = Mention
    template_name = "app/mention_detail.html"
    context_object_name = "mention"

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (super().get_queryset().select_related('filiere')
                .annotate(
                    nb_promotions=Count(
                        'promotions',
                        filter=~Q(promotions__nom__istartswith='Bachelier'),
                        distinct=True),
                    nb_etudiants=Count(
                        'promotions__etudiants',
                        filter=~Q(promotions__nom__istartswith='Bachelier'),
                        distinct=True),
                    nb_cours=Count(
                        'promotions__cours',
                        filter=~Q(promotions__nom__istartswith='Bachelier'),
                        distinct=True),
                    nb_enseignants=Count(
                        'promotions__cours__enseignant',
                        filter=~Q(promotions__nom__istartswith='Bachelier'),
                        distinct=True),
                ))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['promotions'] = (self.object.promotions
                             .exclude(nom__istartswith='Bachelier')
                             .annotate(
                                 nb_etudiants=Count('etudiants', distinct=True),
                                 nb_cours=Count('cours', distinct=True),
                                 nb_enseignants=Count(
                                     'cours__enseignant', distinct=True),
                             )
                             .order_by('nom'))
        return ctx


class MentionCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Mention
    form_class = MentionForm
    template_name = "app/mention_form.html"
    success_url = reverse_lazy("mention_list")
    success_message = "La mention « %(nom)s » a été créée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class MentionUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Mention
    form_class = MentionForm
    template_name = "app/mention_form.html"
    success_url = reverse_lazy("mention_list")
    success_message = "La mention « %(nom)s » a été modifiée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class MentionDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Mention
    template_name = "app/mention_confirm_delete.html"
    success_url = reverse_lazy("mention_list")

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)
    success_message = "La mention « %(object)s » a été supprimée."


@login_required
def promotion_bulk_delete(request):
    """Suppression en groupe de promotions sélectionnées."""
    refuser_enseignant(request)
    if request.method == 'POST':
        pks = request.POST.getlist('promotion_ids')
        if not pks:
            messages.warning(request, "Aucune promotion n'a été sélectionnée pour la suppression.")
            return redirect('promotion_list')

        with transaction.atomic():
            promotions = Promotion.objects.filter(pk__in=pks)
            count = promotions.count()
            promotions.delete()

        messages.success(request, f"{count} promotion(s) supprimée(s) avec succès.")
    return redirect('promotion_list')


# --- CRUD ENSEIGNANT ---

class EnseignantListView(SafePaginationMixin, ListView):
    model = Enseignant
    template_name = "app/enseignant_list.html"
    context_object_name = "enseignants"
    paginate_by = 25

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        q = self.request.GET.get('q', '').strip()
        if q:
            # Recherche en base (indexée) : noms ou email.
            return (Enseignant.objects
                    .filter(Q(noms__icontains=q) | Q(email__icontains=q))
                    .order_by('noms'))
        return (super().get_queryset()
                .annotate(nb_cours=Count('cours', distinct=True))
                .order_by('noms'))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['q'] = self.request.GET.get('q', '').strip()
        # Chaîne de requête conservant les filtres pour les liens de tri et
        # de pagination (sans le paramètre page).
        params = self.request.GET.copy()
        params.pop('page', None)
        context['qs'] = params.urlencode()
        return context


class EnseignantCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Enseignant
    form_class = EnseignantForm
    template_name = "app/enseignant_form.html"
    success_url = reverse_lazy("enseignant_list")
    success_message = "L'enseignant « %(noms)s » a été créé."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class EnseignantUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Enseignant
    form_class = EnseignantForm
    template_name = "app/enseignant_form.html"
    success_url = reverse_lazy("enseignant_list")
    success_message = "L'enseignant « %(noms)s » a été modifié."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class EnseignantDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Enseignant
    template_name = "app/enseignant_confirm_delete.html"
    success_url = reverse_lazy("enseignant_list")

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

class EnseignantUserCreateView(LoginRequiredMixin, CreateView):
    """Crée un compte utilisateur et le lie à un enseignant existant."""
    model = User
    form_class = EnseignantUserForm
    template_name = "app/enseignant_user_form.html"
    success_url = reverse_lazy("enseignant_detail")

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse_lazy("enseignant_detail", kwargs={"pk": self.object.enseignant.pk})

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        enseignant = self.get_object()
        kwargs['initial'] = {
            'username': enseignant.noms.replace(' ', '_').lower(),
            'email': enseignant.email,
        }
        return kwargs

    def form_valid(self, form):
        user = form.save(commit=False)
        # Définir le mot de passe via la méthode sécurisée de Django.
        # Si le champ est laissé vide, on utilise le mot de passe par
        # défaut défini dans EnseignantUserForm (défaut : "demo").
        password = form.cleaned_data.get("password1") or form.default_password
        user.set_password(password)
        user.save()
        # Lier l'utilisateur au compte de l'enseignant.
        enseignant = self.get_object()
        enseignant.user = user
        enseignant.save(update_fields=['user'])
        messages.success(
            self.request,
            "Le compte utilisateur « %s » a été créé pour %s."
            % (user.username, enseignant.noms),
        )
        return super().form_valid(form)

    def get_object(self):
        return get_object_or_404(Enseignant, pk=self.kwargs['pk'])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['enseignant'] = self.get_object()
        return context
    success_message = "L'enseignant « %(object)s » a été supprimé."


class EnseignantPasswordResetView(LoginRequiredMixin, SuccessMessageMixin, View):
    """Réinitialise le mot de passe de l'utilisateur lié à un enseignant en "demo"."""

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        enseignant = self.get_object()
        user = enseignant.user
        if user is None:
            # Aucun compte lié : on redirige vers la création du compte.
            return redirect('enseignant_user_create', pk=enseignant.pk)
        user.set_password('demo')
        user.save()
        messages.success(
            request,
            'Le mot de passe de « %s » a été réinitialisé à « demo ».'
            % enseignant.noms,
        )
        return redirect('enseignant_detail', pk=enseignant.pk)

    def get(self, request, *args, **kwargs):
        # Méthode GET : redirection vers la fiche détaillée (on n’autorise que
        # le formulaire POST pour éviter les réinitialisations par erreur).
        return redirect('enseignant_detail', pk=kwargs['pk'])

    def get_object(self):
        return get_object_or_404(Enseignant, pk=self.kwargs['pk'])


class EnseignantDetailView(DetailView):
    """Fiche détaillée d'un enseignant : cours, promotions et examens."""

    model = Enseignant
    template_name = "app/enseignant_detail.html"
    context_object_name = "enseignant"

    def get_queryset(self):
        return super().get_queryset().prefetch_related(
            Prefetch('cours', queryset=Cours.objects.select_related('promotion')))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        enseignant = self.object
        cours = (enseignant.cours
                 .select_related('promotion')
                 .order_by('promotion__nom', 'nom'))
        promotions = (Promotion.objects
                      .filter(cours__enseignant=enseignant)
                      .distinct()
                      .order_by('nom'))
        examens = (Examen.objects
                   .filter(cours__enseignant=enseignant)
                   .select_related('cours__promotion', 'session')
                   .annotate(nb_inscriptions=Count('inscriptions', distinct=True))
                   .order_by('date_examen'))
        nb_etudiants = (Etudiant.objects
                        .filter(promotion__cours__enseignant=enseignant)
                        .distinct()
                        .count())
        # Jurys de défense : étudiants L3 pour lesquels cet enseignant est
        # Directeur, 1er ou 2ème Lecteur (fiche de cotation du projet tutoré).
        jurys = (CotationProjetTutore.objects
                 .filter(Q(directeur=enseignant) | Q(lecteur1=enseignant)
                         | Q(lecteur2=enseignant))
                 .select_related('etudiant', 'etudiant__promotion',
                                 'directeur', 'lecteur1', 'lecteur2')
                 .order_by('etudiant__noms'))
        ctx.update({
            'cours': cours,
            'promotions': promotions,
            'examens': examens,
            'nb_etudiants': nb_etudiants,
            'jurys': jurys,
        })
        return ctx

        return ctx


# --- DETAIL COURS ---
class CoursDetailView(DetailView):
    """Fiche détaillée d'un cours : enseignant, promotion, examens et notes."""

    model = Cours
    template_name = "app/cours_detail.html"
    context_object_name = "cours"

    def get_queryset(self):
        return cours_accessible_par_enseignant(super().get_queryset(), self.request)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        cours = self.object
        examens = (Examen.objects
                   .filter(cours=cours)
                   .select_related('session', 'cours__promotion',
                                   'cours__enseignant')
                   .annotate(nb_inscriptions=Count('inscriptions', distinct=True))
                   .order_by('date_examen'))
        inscriptions = (Inscription.objects
                        .filter(examen__cours=cours)
                        .select_related('etudiant__promotion', 'examen',
                                        'examen__session')
                        .order_by('examen__date_examen', 'etudiant__noms'))
        # Moyenne du cours : moyenne des moyennes des inscriptions notées.
        notes = [i.note for i in inscriptions if i.note is not None]
        moyenne = round(sum(notes) / len(notes), 2) if notes else None
        nb_etudiants = (Etudiant.objects
                        .filter(inscriptions__examen__cours=cours)
                        .distinct()
                        .count())
        ctx.update({
            'examens': examens,
            'inscriptions': inscriptions,
            'moyenne': moyenne,
            'nb_etudiants': nb_etudiants,
        })
        return ctx


def _dessiner_fiche_prestation(c, cours, numero_page, total_pages):
    """Dessine une page A4 portrait de la fiche de prestation d'un cours."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase.pdfmetrics import stringWidth

    page_width, page_height = A4
    margin = 28
    navy = colors.HexColor('#18334A')
    ink = colors.HexColor('#233746')
    muted = colors.HexColor('#263741')
    brass = colors.HexColor('#66502B')
    rule = colors.HexColor('#737D7F')
    paper = colors.HexColor('#FBFAF6')

    def fit_text(value, x, y, max_width, size=9, font='Helvetica-Bold'):
        value = str(value or '')
        while size > 6 and stringWidth(value, font, size) > max_width:
            size -= .25
        c.setFont(font, size)
        c.drawString(x, y, value)

    c.setFillColor(muted)
    c.setFont('Helvetica', 8)
    c.drawCentredString(page_width / 2, page_height - 23,
                        'RÉPUBLIQUE DÉMOCRATIQUE DU CONGO')
    c.setFillColor(navy)
    c.setFont('Helvetica-Bold', 8.5)
    c.drawCentredString(page_width / 2, page_height - 36,
                        'ÉCOLE SUPÉRIEURE DE FORMATION DES CADRES')
    c.setFont('Helvetica-Bold', 12)
    c.drawCentredString(page_width / 2, page_height - 48, 'ESFORCA')
    c.setStrokeColor(brass)
    c.setLineWidth(1.1)
    c.line(margin, page_height - 58, page_width - margin, page_height - 58)

    c.setFillColor(ink)
    c.setFont('Helvetica-Bold', 14)
    c.drawString(margin, page_height - 80,
                 'FICHE DE PRESTATION DES ENSEIGNEMENTS')
    c.setFillColor(muted)
    c.setFont('Helvetica', 8)
    c.drawString(margin, page_height - 94,
                 'Document de suivi des séances réalisées')
    c.drawRightString(page_width - margin, page_height - 94,
                      f'Fiche {numero_page} / {total_pages}')

    box_top = page_height - 108
    row_height = 29
    box_bottom = box_top - 2 * row_height
    box_width = page_width - 2 * margin
    c.setFillColor(paper)
    c.setStrokeColor(rule)
    c.roundRect(margin, box_bottom, box_width, 2 * row_height,
                4, fill=1, stroke=1)
    c.line(margin, box_top - row_height, page_width - margin,
           box_top - row_height)

    def field(x, top, width, label, value, size=9):
        c.setFillColor(muted)
        label_size = 6.7
        while (label_size > 5.5 and
               stringWidth(label.upper(), 'Helvetica', label_size) > width - 14):
            label_size -= .2
        c.setFont('Helvetica', label_size)
        c.drawString(x + 7, top - 8.5, label.upper())
        fit_text(value, x + 7, top - 19.5, width - 14, size)

    widths_top = [box_width * .46, box_width * .18,
                  box_width * .22, box_width * .14]
    x = margin
    top_fields = [
        ('Cours', cours.nom),
        ('Promotion', cours.promotion.nom),
        ('Titulaire', cours.enseignant.noms if cours.enseignant else 'À compléter'),
        ('Téléphone', '________________'),
    ]
    for width, (label, value) in zip(widths_top, top_fields):
        field(x, box_top, width, label, value, 9)
        x += width
        if x < page_width - margin - 1:
            c.setStrokeColor(rule)
            c.line(x, box_top - row_height, x, box_top)

    widths_bottom = [box_width * .22, box_width * .22,
                     box_width * .14, box_width * .20, box_width * .22]
    bottom_fields = [
        ('Date de début', '__/__/____'),
        ('Date de fin', '__/__/____'),
        ('Coefficient', str(cours.coefficient)),
        ('Séances prévues', str(cours.nombre_seances_prestation)),
        ('Volume horaire', str(cours.volume_horaire)),
    ]
    x = margin
    for width, (label, value) in zip(widths_bottom, bottom_fields):
        field(x, box_top - row_height, width, label, value, 9)
        x += width
        if x < page_width - margin - 1:
            c.setStrokeColor(rule)
            c.line(x, box_bottom, x, box_top - row_height)

    table_x = margin
    table_top = box_bottom - 14
    header_height = 21
    columns = [24, 52, 205, 55, 78, 62, 63]
    headings = ['N°', 'DATE', 'CONTENU / ACTIVITÉ PÉDAGOGIQUE',
                'HEURES PRESTÉES', 'SIGNATURE DU TITULAIRE',
                'VISA FILIÈRE', 'VISA APPARITAIRE']
    c.setFillColor(navy)
    c.rect(table_x, table_top - header_height, box_width, header_height,
           fill=1, stroke=0)
    c.setFillColor(colors.white)
    x = table_x
    for width, heading in zip(columns, headings):
        heading_size = 6.8
        lines = []
        line = ''
        for word in heading.split():
            candidate = f'{line} {word}'.strip()
            if (line and stringWidth(candidate, 'Helvetica-Bold', heading_size)
                    > width - 6):
                lines.append(line)
                line = word
            else:
                line = candidate
        if line:
            lines.append(line)
        line_height = 7
        first_line_y = (table_top -
                        (header_height - len(lines) * line_height) / 2 - 5)
        c.setFont('Helvetica-Bold', heading_size)
        for index, text in enumerate(lines):
            c.drawCentredString(x + width / 2,
                                first_line_y - index * line_height, text)
        x += width

    total_sessions = cours.nombre_seances_prestation
    sessions_par_page = (total_sessions + total_pages - 1) // total_pages
    start_num = (numero_page - 1) * sessions_par_page
    rows = min(sessions_par_page, total_sessions - start_num)
    row_height = min(30, (table_top - header_height - 55) / max(rows, 1))
    grid_top = table_top - header_height
    grid_bottom = grid_top - rows * row_height
    for index in range(rows):
        y_top = grid_top - index * row_height
        y_bottom = y_top - row_height
        c.setFillColor(colors.white if index % 2 else paper)
        c.rect(table_x, y_bottom, box_width, row_height,
               fill=1, stroke=0)
        c.setFillColor(muted)
        c.setFont('Helvetica', 8)
        c.drawCentredString(table_x + columns[0] / 2,
                            y_bottom + row_height / 2 - 2.5,
                            str(start_num + index + 1))

    c.setStrokeColor(rule)
    c.setLineWidth(.45)
    c.rect(table_x, grid_bottom, box_width,
           header_height + rows * row_height, fill=0, stroke=1)
    for index in range(1, rows + 1):
        y = grid_top - index * row_height
        c.line(table_x, y, table_x + box_width, y)
    x = table_x
    for width in columns[:-1]:
        x += width
        c.line(x, grid_bottom, x, table_top)

    c.setFillColor(muted)
    c.setFont('Helvetica', 7)
    c.drawString(margin, 17,
                 'Chaque ligne correspond à une séance de prestation. '
                 'À compléter après réalisation du cours.')
    c.drawRightString(page_width - margin, 17,
                      f'ESFORCA  ·  {cours.promotion.nom}')
    c.showPage()


def _generer_fiches_prestation(cours_list, filename):
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4

    cours_list = list(cours_list)
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4, pageCompression=1)
    pdf.setTitle('Fiches de prestation des enseignements')
    pdf.setAuthor('ESFORCA')
    for cours in cours_list:
        total_sessions = cours.nombre_seances_prestation
        # Limiter à 20 séances par page pour conserver des lignes hautes.
        total_pages = (total_sessions + 19) // 20
        for page_number in range(1, total_pages + 1):
            _dessiner_fiche_prestation(pdf, cours, page_number, total_pages)
    pdf.save()
    buffer.seek(0)
    return FileResponse(buffer, as_attachment=False, filename=filename,
                        content_type='application/pdf')


@login_required
def cours_fiche_prestation_pdf(request, pk):
    cours = get_object_or_404(cours_accessible_par_enseignant(
        Cours.objects.select_related('promotion', 'enseignant'), request), pk=pk)
    nom_fichier = (f'fiche-prestation-{cours.pk}-'
                   f'{slugify(cours.nom) or "cours"}.pdf')
    return _generer_fiches_prestation([cours], nom_fichier)


@login_required
def cours_fiches_prestation_pdf(request):
    cours = cours_accessible_par_enseignant(
        Cours.objects.select_related('promotion', 'enseignant'), request)
    promotion = request.GET.get('promotion', '').strip()
    if promotion.isdigit():
        cours = cours.filter(promotion_id=int(promotion))
    cours = cours.order_by('promotion__nom', 'nom')
    nom_fichier = ('fiches-prestation-cours.pdf' if not promotion.isdigit()
                   else f'fiches-prestation-promotion-{promotion}.pdf')
    return _generer_fiches_prestation(cours, nom_fichier)


@login_required
def cours_fiches_prestation_selection_pdf(request):
    """Aperçu PDF des fiches correspondant aux cours cochés dans la liste."""
    pks = request.GET.getlist('cours_ids') or request.POST.getlist('cours_ids')
    ids = [int(pk) for pk in pks if pk.isdigit()]
    if not ids:
        return redirect('cours_list')
    cours = (cours_accessible_par_enseignant(
        Cours.objects.select_related('promotion', 'enseignant'), request)
             .filter(pk__in=ids).order_by('promotion__nom', 'nom'))
    return _generer_fiches_prestation(cours, 'fiches-prestation-selection.pdf')


@login_required
def cours_bulk_delete(request):
    """Suppression en groupe de cours sélectionnés."""
    refuser_enseignant(request)
    if request.method == 'POST':
        pks = request.POST.getlist('cours_ids')
        if not pks:
            messages.warning(request, "Aucun cours n'a été sélectionné pour la suppression.")
            return redirect('cours_list')

        with transaction.atomic():
            cours_qs = Cours.objects.filter(pk__in=pks)
            count = cours_qs.count()
            cours_qs.delete()

        messages.success(request, f"{count} cours supprimé(s) avec succès.")
    return redirect('cours_list')


# --- CRUD SESSION ---

class SessionListView(SafePaginationMixin, ListView):
    model = Session
    template_name = "app/session_list.html"
    context_object_name = "sessions"
    paginate_by = 25

    def get_queryset(self):
        if utilisateur_est_enseignant(self.request):
            enseignant = enseignant_connecte(self.request)
            if enseignant is None:
                return Session.objects.none()
            return (Session.objects.filter(examens__cours__enseignant=enseignant)
                    .distinct().order_by('-date_debut'))
        return super().get_queryset()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['is_teacher'] = utilisateur_est_enseignant(self.request)
        return context


def _donnees_participants_session(session):
    """Données partagées par la vue détail et l'export PDF des participants.

    Retourne (examens, participants_par_promotion, nb_inscriptions,
    nb_participants) : les participants sont les étudiants uniques inscrits
    à au moins un examen de la session, regroupés par promotion.
    """
    examens = (session.examens
               .select_related('cours__promotion', 'cours__enseignant')
               .prefetch_related(Prefetch(
                   'inscriptions',
                   queryset=Inscription.objects
                   .select_related('etudiant')
                   .order_by('etudiant__noms')))
               .order_by('date_examen', 'cours__nom'))
    participants_ids = set()
    nb_inscriptions = 0
    for examen in examens:
        inscriptions = examen.inscriptions.all()  # préchargé (Prefetch)
        nb_inscriptions += len(inscriptions)
        participants_ids.update(ins.etudiant_id for ins in inscriptions)

    participants = (Etudiant.objects
                    .filter(pk__in=participants_ids)
                    .select_related('promotion')
                    .annotate(nb_examens=Count(
                        'inscriptions',
                        filter=Q(inscriptions__examen__session=session)))
                    .order_by('promotion__nom', 'noms'))

    groupes = OrderedDict()
    for etu in participants:
        groupes.setdefault(etu.promotion, []).append(etu)
    return examens, list(groupes.items()), nb_inscriptions, len(participants_ids)


def _donnees_grille(grille):
    """Données d'une grille, prêtes pour l'affichage.

    Factorise la préparation commune à l'onglet « Grilles » du détail de
    session et à la page d'aperçu : UE triées, notes indexées par
    (ligne, UE), et pour chaque ligne la liste des notes dans l'ordre exact
    des colonnes.
    """
    ues = list(grille.ues.order_by('semestre', 'ordre', 'intitule'))
    notes = {
        (note.ligne_id, note.ue_id): note
        for note in GrilleNote.objects.filter(ligne__grille=grille)
    }
    lignes = []
    for ligne in grille.lignes.select_related('etudiant'):
        lignes.append({
            'ligne': ligne,
            'notes': [notes.get((ligne.pk, ue.pk)) for ue in ues],
        })
    return {
        'grille': grille,
        'ues': ues,
        'ues_s1': [ue for ue in ues if ue.semestre == 1],
        'ues_s2': [ue for ue in ues if ue.semestre == 2],
        'lignes': lignes,
    }


def _grilles_session(session):
    """Grilles d'une session, préparées pour l'affichage.

    Les structures sont construites ici plutôt que dans le gabarit : un
    traducteur Django ne peut pas indexer un dictionnaire de notes, et un
    accès `ligne.notes.get(ue)` en template déclencherait une requête par
    cellule (30 UE × N étudiants). Trois requêtes par grille suffisent.

    Retourne une liste de dictionnaires : `grille`, `ues` (triées),
    `ues_s1`, `ues_s2` et `lignes` — chaque ligne portant ses notes dans
    l'ordre exact des colonnes.
    """
    grilles = (Grille.objects
               .filter(session=session)
               .select_related('promotion')
               .order_by('promotion__nom'))
    return [_donnees_grille(grille) for grille in grilles]


class SessionDetailView(DetailView):
    """Détail d'une session : examens programmés et participants.

    Les participants d'un examen sont ses inscriptions (modèle Inscription).
    L'onglet « Participants » regroupe les étudiants uniques de la session par
    promotion ; l'onglet « Cours » liste les examens programmés.
    """

    model = Session
    template_name = "app/session_detail.html"
    context_object_name = "session"

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        session = self.object
        examens, groupes, nb_inscriptions, nb_participants = \
            _donnees_participants_session(session)
        participants = [etu for _, etus in groupes for etu in etus]

        # Les grilles sont rattachées à la session à l'import. L'onglet
        # « Grilles » liste chaque promotion de la session avec sa grille
        # (ou un bouton d'import si elle n'existe pas encore).
        grilles = _grilles_session(session)
        grille_par_promotion = {
            element['grille'].promotion_id: element for element in grilles
        }
        promotions_session = list(
            Promotion.objects
            .filter(cours__examens__session=session)
            .distinct().order_by('nom'))
        promotions_grilles = [
            {'promotion': promotion,
             'grille': grille_par_promotion.get(promotion.pk)}
            for promotion in promotions_session
        ]

        ctx.update({
            'examens': examens,
            'nb_inscriptions': nb_inscriptions,
            'nb_participants': nb_participants,
            'participants': participants,
            'participants_par_promotion': groupes,
            'grilles': grilles,
            'nb_grilles': len(grilles),
            'promotions_grilles': promotions_grilles,
            'promotions_sans_grille': [
                item['promotion'] for item in promotions_grilles
                if item['grille'] is None
            ],
        })
        return ctx


@login_required
def session_participants_pdf(request, pk):
    """Exporte en PDF la liste des participants d'une session.

    Une section par promotion (étudiants uniques de la session), avec
    n°, n° étudiant, nom et nombre d'examens suivis — même contenu que
    l'onglet « Participants » du détail de la session.
    """
    refuser_enseignant(request)
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    session = get_object_or_404(Session, pk=pk)
    _, groupes, _, nb_participants = _donnees_participants_session(session)
    tampon = BytesIO()
    doc = SimpleDocTemplate(
        tampon, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm,
        topMargin=15 * mm, bottomMargin=15 * mm,
        title=f"Participants - {session.nom}")
    styles = getSampleStyleSheet()
    elements = [
        Paragraph(f"Liste des participants — {session.nom}",
                  styles['Title']),
        Paragraph(
            f"{session.get_semestre_display()} · "
            f"{session.get_type_session_display()} · "
            f"du {session.date_debut:%d/%m/%Y} au {session.date_fin:%d/%m/%Y} · "
            f"{nb_participants} participant(s)",
            styles['Normal']),
        Spacer(1, 6 * mm),
    ]
    if not groupes:
        elements.append(Paragraph(
            "Aucun participant inscrit pour cette session.", styles['Normal']))
    for promotion, etudiants in groupes:
        elements.append(Paragraph(
            f"{promotion.nom} — {len(etudiants)} participant(s)",
            styles['Heading2']))
        lignes = [['N°', 'Nom et prénoms', 'Examens']]
        for i, etu in enumerate(etudiants, start=1):
            lignes.append([
                str(i), f"{etu.noms}", str(etu.nb_examens)])
        tableau = Table(lignes, colWidths=[12 * mm, 132 * mm, 20 * mm])
        tableau.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#212529')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('FONTSIZE', (0, 0), (-1, -1), 9),
            ('ALIGN', (0, 0), (0, -1), 'RIGHT'),
            ('ALIGN', (-1, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1),
             [colors.white, colors.HexColor('#f2f2f2')]),
        ]))
        elements.append(tableau)
        elements.append(Spacer(1, 5 * mm))
    doc.build(elements)
    tampon.seek(0)
    return FileResponse(
        tampon, as_attachment=True, content_type='application/pdf',
        filename=f"participants-{slugify(session.nom)}.pdf")


def _cle_annee(annee):
    """Clé de tri d'une année académique (« 2025-2026 » -> [2025, 2026])."""
    return [int(partie) for partie in (annee or '').replace(' ', '').split('-')
            if partie.isdigit()]


def _libelle_annee(annee):
    """Année académique présentable : « 2023 - 2024 » -> « 2023-2024 ».

    Les grilles importées portent parfois l'année avec des espaces autour du
    tiret ; le libellé est normalisé pour les noms de fichiers et les titres.
    """
    return '-'.join(partie for partie in annee.replace(' ', '').split('-')
                    if partie)


def _donnees_ues_a_reprendre(etudiant):
    """UE à reprendre d'un étudiant, toutes années confondues.

    Réutilise `_ues_a_reprendre` (la règle même de la délibération : note
    sous 10/20 ou UE non notée) sur *toutes* les grilles fréquentées
    par l'étudiant — promotion courante comme années antérieures — puis
    aplatit le résultat en une entrée par UE échouée, prête pour
    l'impression : `annee_academique`, `promotion`, `ue`, `note` et `ligne`
    (décision et moyenne délibérées).

    Retourne `(elements, nb_credits)`.
    """
    grille_lignes = list(
        GrilleEtudiant.objects
        .select_related('grille', 'grille__promotion')
        .filter(etudiant=etudiant)
        .order_by('-grille__annee_academique', '-grille__id'))
    elements = []
    for groupe in _ues_a_reprendre(grille_lignes):
        for note in groupe['ues']:
            elements.append({
                'annee_academique': groupe['grille'].annee_academique,
                'promotion': groupe['grille'].promotion,
                'ue': note.ue,
                'note': note,
                'ligne': groupe['ligne'],
            })
    return elements, sum(element['ue'].credits for element in elements)


def promotion_cours_pdf(request, pk):
    """Prévisualise dans le navigateur les cours d'une promotion en PDF."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    promotion = get_object_or_404(Promotion, pk=pk)
    cours = list(promotion.cours.select_related('enseignant').order_by('nom'))
    nb_enseignants = len({c.enseignant_id for c in cours if c.enseignant_id})

    styles = getSampleStyleSheet()
    style_titre = ParagraphStyle(
        'TitreCoursPromotion', parent=styles['Title'],
        fontSize=17, leading=21, textColor=colors.HexColor('#18334A'),
        spaceAfter=2 * mm)
    style_sous_titre = ParagraphStyle(
        'SousTitreCoursPromotion', parent=styles['Heading2'],
        fontSize=11, leading=14, textColor=colors.HexColor('#263741'),
        spaceAfter=2 * mm)
    style_meta = ParagraphStyle(
        'MetaCoursPromotion', parent=styles['Normal'],
        fontSize=9, leading=12, textColor=colors.HexColor('#46545C'))
    style_cours = ParagraphStyle(
        'NomCoursPromotion', parent=styles['Normal'], fontName='Helvetica-Bold',
        fontSize=8, leading=10)
    style_cellule = ParagraphStyle(
        'CelluleCoursPromotion', parent=styles['Normal'],
        fontSize=8, leading=10)

    donnees = [[
        'N°', 'Cours', 'Enseignant', 'Coef.', 'Volume horaire (h)']]
    for numero, cours_item in enumerate(cours, start=1):
        donnees.append([
            str(numero),
            Paragraph(escape(cours_item.nom), style_cours),
            Paragraph(escape(cours_item.enseignant.noms
                             if cours_item.enseignant else '—'), style_cellule),
            str(cours_item.coefficient),
            str(cours_item.volume_horaire),
        ])
    if not cours:
        donnees.append([
            Paragraph('Aucun cours rattaché à cette promotion.', style_cellule),
            '', '', '', '',
        ])

    tampon = BytesIO()
    doc = SimpleDocTemplate(
        tampon, pagesize=A4,
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title=f'Cours et enseignants - {promotion.nom}')
    largeurs = [9 * mm, 70 * mm, 66 * mm, 15 * mm, 28 * mm]
    tableau = Table(donnees, colWidths=largeurs, repeatRows=1,
                    hAlign='LEFT')
    styles_tableau = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#18334A')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 8),
        ('GRID', (0, 0), (-1, -1), .4, colors.HexColor('#A6AAA5')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1),
         [colors.white, colors.HexColor('#F2F5F7')]),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 1), (0, -1), 'CENTER'),
        ('ALIGN', (3, 1), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]
    if not cours:
        styles_tableau.append(('SPAN', (0, 1), (-1, 1)))
    tableau.setStyle(TableStyle(styles_tableau))

    date_impression = timezone.localtime().strftime('%d/%m/%Y %H:%M')
    elements = [
        Paragraph(escape(promotion.nom), style_titre),
        Paragraph('Cours et enseignants affectés', style_sous_titre),
        Paragraph(
            f'{len(cours)} cours · {nb_enseignants} enseignant(s) · '
            f'Imprimé le {date_impression}', style_meta),
        Spacer(1, 5 * mm),
        tableau,
    ]
    doc.build(elements)
    tampon.seek(0)
    filename = f'cours-{slugify(promotion.nom)}.pdf'
    return FileResponse(tampon, as_attachment=False,
                        content_type='application/pdf', filename=filename)


@login_required
def promotion_ues_a_reprendre_pdf(request, pk):
    """Imprime dans un seul PDF les UE à reprendre par les étudiants d'une promotion.

    Pour chaque étudiant de la promotion actuelle, la recherche couvre toutes
    ses grilles (y compris les années antérieures), comme le relevé individuel.
    """
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    promotion = get_object_or_404(Promotion, pk=pk)
    etudiants = list(Etudiant.objects.filter(promotion=promotion)
                     .order_by('noms', 'pk'))
    ids_etudiants = [e.pk for e in etudiants]

    lignes = list(
        GrilleEtudiant.objects
        .filter(etudiant_id__in=ids_etudiants)
        .select_related('etudiant', 'grille', 'grille__promotion')
        .order_by('etudiant__noms', '-grille__annee_academique',
                  '-grille__id', '-pk'))
    lignes_par_etudiant = defaultdict(list)
    for ligne in lignes:
        lignes_par_etudiant[ligne.etudiant_id].append(ligne)

    notes_par_ligne = defaultdict(list)
    for note in (GrilleNote.objects
                 .filter(ligne_id__in=[ligne.pk for ligne in lignes])
                 .select_related('ue')):
        if not note.est_validee:
            notes_par_ligne[note.ligne_id].append(note)

    for notes in notes_par_ligne.values():
        notes.sort(key=lambda n: (n.ue.semestre or 0, n.ue.ordre or 0,
                                  n.ue.intitule))

    styles = getSampleStyleSheet()
    style_titre = ParagraphStyle(
        'TitreReprisesPromotion', parent=styles['Title'],
        fontSize=17, leading=21, textColor=colors.HexColor('#17365d'),
        spaceAfter=4 * mm)
    style_meta = ParagraphStyle(
        'MetaReprisesPromotion', parent=styles['Normal'],
        fontSize=9, leading=12, textColor=colors.HexColor('#495057'))
    style_cellule = ParagraphStyle(
        'CelluleReprisesPromotion', parent=styles['Normal'],
        fontSize=8, leading=10)
    style_nom = ParagraphStyle(
        'NomReprisesPromotion', parent=style_cellule,
        fontName='Helvetica-Bold')
    style_promotion = ParagraphStyle(
        'PromotionReprisesPromotion', parent=style_cellule,
        fontName='Helvetica-Bold', textColor=colors.HexColor('#17365d'))
    style_deliberation = ParagraphStyle(
        'DeliberationReprisesPromotion', parent=style_cellule,
        fontName='Helvetica-Oblique', textColor=colors.HexColor('#495057'))

    donnees = [['N° UE', 'Unité d’enseignement', 'Semestre', 'Crédits',
                'Note /20']]
    total_ues = total_credits = nb_etudiants_concernes = 0
    lignes_entetes_etudiants = []
    lignes_entetes_promotions = []
    lignes_entetes_deliberations = []
    for etudiant in etudiants:
        lignes_etu = lignes_par_etudiant.get(etudiant.pk, [])
        notes_etu = [note for ligne in lignes_etu
                     for note in notes_par_ligne.get(ligne.pk, [])]
        if not notes_etu:
            continue
        nb_etudiants_concernes += 1
        total_ues += len(notes_etu)
        credits_etu = sum(note.ue.credits for note in notes_etu)
        total_credits += credits_etu
        lignes_entetes_etudiants.append(len(donnees))
        matricule = escape(etudiant.numero_etudiant or '—')
        donnees.append([Paragraph(
            f'Étudiant {nb_etudiants_concernes} — '
            f'{escape(etudiant.noms)} · {matricule} · '
            f'{len(notes_etu)} UE à reprendre · {credits_etu} crédit(s)',
            style_nom), '', '', '', ''])

        lignes_par_promotion = OrderedDict()
        for ligne in lignes_etu:
            notes_ligne = notes_par_ligne.get(ligne.pk, [])
            if notes_ligne:
                promotion_ligne = ligne.grille.promotion
                lignes_par_promotion.setdefault(
                    promotion_ligne.pk, (promotion_ligne, []))[1].append(ligne)

        for promotion_ligne, lignes_promotion in lignes_par_promotion.values():
            nb_ues_promotion = sum(
                len(notes_par_ligne.get(ligne.pk, []))
                for ligne in lignes_promotion)
            lignes_entetes_promotions.append(len(donnees))
            donnees.append([Paragraph(
                f'{escape(promotion_ligne.nom)} · '
                f'{nb_ues_promotion} UE à reprendre',
                style_promotion), '', '', ''])
            for ligne in lignes_promotion:
                notes_ligne = notes_par_ligne.get(ligne.pk, [])
                moyenne = (f'{ligne.moyenne_affichee}/20'
                           if ligne.moyenne_affichee else '—')
                decision = ligne.get_decision_display() or '—'
                lignes_entetes_deliberations.append(len(donnees))
                donnees.append([Paragraph(
                    f'Année {escape(ligne.grille.annee_academique or "—")} '
                    f'· Décision de délibération : {escape(decision)} '
                    f'· Moyenne : {escape(moyenne)}',
                    style_deliberation), '', '', ''])
                for numero_ue, note in enumerate(notes_ligne, start=1):
                    donnees.append([
                        str(numero_ue),
                        Paragraph(escape(note.ue.intitule), style_cellule),
                        str(note.ue.semestre or '—'),
                        str(note.ue.credits),
                        note.note_affichee if note.est_notee else 'Non notée',
                    ])

    if total_ues == 0:
        donnees.append([
            Paragraph('Aucune UE à reprendre pour les étudiants de cette promotion.',
                      style_cellule), '', '', '', '',
        ])

    tampon = BytesIO()
    doc = SimpleDocTemplate(
        tampon, pagesize=landscape(A4),
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=12 * mm, bottomMargin=12 * mm,
        title=f'UE à reprendre - {promotion.nom}')
    largeurs = [12 * mm, 182 * mm, 22 * mm, 25 * mm, 28 * mm]
    tableau = Table(donnees, colWidths=largeurs, repeatRows=1,
                    hAlign='LEFT')
    styles_tableau = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#17365d')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 8),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#adb5bd')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 1), (0, -1), 'CENTER'),
        ('ALIGN', (2, 1), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]
    if total_ues == 0:
        styles_tableau.append(('SPAN', (0, 1), (-1, 1)))
    else:
        for row_index in lignes_entetes_etudiants:
            styles_tableau.extend([
                ('SPAN', (0, row_index), (-1, row_index)),
                ('BACKGROUND', (0, row_index), (-1, row_index),
                 colors.HexColor('#e9eff7')),
                ('LINEABOVE', (0, row_index), (-1, row_index), 0.8,
                 colors.HexColor('#17365d')),
                ('LEFTPADDING', (0, row_index), (-1, row_index), 7),
                ('TOPPADDING', (0, row_index), (-1, row_index), 6),
                ('BOTTOMPADDING', (0, row_index), (-1, row_index), 6),
            ])
        for row_index in lignes_entetes_promotions:
            styles_tableau.extend([
                ('SPAN', (0, row_index), (-1, row_index)),
                ('BACKGROUND', (0, row_index), (-1, row_index),
                 colors.HexColor('#f1f5f9')),
                ('LEFTPADDING', (0, row_index), (-1, row_index), 14),
                ('TOPPADDING', (0, row_index), (-1, row_index), 5),
                ('BOTTOMPADDING', (0, row_index), (-1, row_index), 4),
            ])
        for row_index in lignes_entetes_deliberations:
            styles_tableau.extend([
                ('SPAN', (0, row_index), (-1, row_index)),
                ('BACKGROUND', (0, row_index), (-1, row_index),
                 colors.HexColor('#fafbfc')),
                ('LEFTPADDING', (0, row_index), (-1, row_index), 22),
                ('TOPPADDING', (0, row_index), (-1, row_index), 4),
                ('BOTTOMPADDING', (0, row_index), (-1, row_index), 4),
            ])
    tableau.setStyle(TableStyle(styles_tableau))
    elements = [
        Paragraph(
            f'UE À REPRENDRE — {escape(promotion.nom.upper())}', style_titre),
        Paragraph(
            f'<b>{escape(promotion.nom)}</b> · {len(etudiants)} étudiant(s) · '
            f'{nb_etudiants_concernes} étudiant(s) avec des UE à reprendre · '
            f'{total_ues} UE · {total_credits} crédit(s)', style_meta),
        Spacer(1, 5 * mm),
        tableau,
    ]
    doc.build(elements)
    tampon.seek(0)
    nom_fichier = f'ues-a-reprendre-{slugify(promotion.nom)}.pdf'
    return FileResponse(tampon, as_attachment=False,
                        content_type='application/pdf', filename=nom_fichier)


@login_required
def etudiant_ues_reprendre_pdf(request, pk):
    """PDF dédié : uniquement les UE à reprendre, toutes années confondues.

    L'en-tête rappelle l'étudiant, sa promotion actuelle et le total des
    crédits à repasser ; le corps liste, année par année (la plus récente
    d'abord) et par promotion, les UE non acquises — note sous 10/20 ou UE
    non notée — avec leur note /20 sans décimale, leur semestre et leurs
    crédits. La décision de délibération appartient à la *promotion* (la
    ligne annuelle de l'étudiant), pas à chaque UE : elle est rappelée une
    seule fois, sous le titre de la section. Un total de crédits clôt chaque
    année : c'est la liste à remettre à l'étudiant pour ses rattrapages.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    etudiant = get_object_or_404(
        Etudiant.objects.select_related('promotion'), pk=pk)
    elements_ues, nb_credits = _donnees_ues_a_reprendre(etudiant)

    # Regroupement par (année, promotion) : une ligne de délibération
    # appartient à une promotion donnée pour une année donnée.
    sections = OrderedDict()
    for element in elements_ues:
        clef = (element['annee_academique'], element['promotion'].nom)
        sections.setdefault(clef, []).append(element)

    tampon = BytesIO()
    doc = SimpleDocTemplate(
        tampon, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm,
        topMargin=15 * mm, bottomMargin=15 * mm,
        title=f"UE a reprendre - {etudiant.noms}")
    styles = getSampleStyleSheet()
    elements = [
        Paragraph("UE à reprendre", styles['Title']),
        Paragraph(
            f"{etudiant.noms} · {etudiant.promotion.nom}", styles['Normal']),
    ]
    if elements_ues:
        annees = []
        for annee, _ in sections:
            if annee not in annees:
                annees.append(annee)
        annees.sort(key=_cle_annee, reverse=True)
        elements.append(Paragraph(
            f"{len(elements_ues)} UE · {nb_credits} crédit(s) à reprendre · "
            f"{len(annees)} année(s) : "
            f"{', '.join(annee or '—' for annee in annees)}",
            styles['Normal']))
    else:
        elements.append(Paragraph(
            "Aucune UE à reprendre sur l'ensemble des années.",
            styles['Normal']))
    elements.append(Spacer(1, 6 * mm))

    if elements_ues:
        en_tete = ['UE', 'Cr.', 'Note', 'Sem.']
        for (annee, promotion_nom), lignes_annee in sorted(
                sections.items(), key=lambda item: _cle_annee(item[0][0]),
                reverse=True):
            # La décision appartient à la *promotion* — c'est la ligne de
            # délibération annuelle de l'étudiant — et non à chaque UE : elle
            # est rappelée une seule fois, sous le titre de la section.
            decisions = []
            for element in lignes_annee:
                libelle = element['ligne'].get_decision_display()
                if libelle and libelle not in decisions:
                    decisions.append(libelle)
            elements.append(Paragraph(
                f"{annee or '—'} — {promotion_nom}", styles['Heading2']))
            elements.append(Paragraph(
                'Décision de délibération (promotion) : '
                f"<b>{' / '.join(decisions) or '—'}</b>", styles['Normal']))
            lignes = [en_tete[:]]
            for element in lignes_annee:
                note = element['note']
                lignes.append([
                    element['ue'].intitule,
                    str(element['ue'].credits),
                    (f"{note.note_affichee}/20" if note.est_notee
                     else 'Non notée'),
                    str(element['ue'].semestre),
                ])
            lignes.append([
                'Total',
                str(sum(item['ue'].credits for item in lignes_annee)),
                '', ''])
            tableau = Table(
                lignes, colWidths=[110 * mm, 14 * mm, 18 * mm, 18 * mm])
            tableau.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#212529')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                ('FONTSIZE', (0, 0), (-1, -1), 9),
                ('ALIGN', (1, 0), (-1, -1), 'CENTER'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
                ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f2f2f2')),
                ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
                ('ROWBACKGROUNDS', (0, 1), (-1, -2),
                 [colors.white, colors.HexColor('#fafafa')]),
            ]))
            elements.append(tableau)
            elements.append(Spacer(1, 5 * mm))

    doc.build(elements)
    tampon.seek(0)
    # Nom de fichier auto-explicatif, lisible sans ouvrir le PDF : nature du
    # document, étudiant, matricule, promotion et période couverte — c'est le
    # nom attendu dans un dossier de rattrapages (« qui ? quoi ? où ?
    # quand ? »). Django encode les accents en RFC 5987 (`filename*`) si le
    # nom de l'étudiant en contient.
    annees = sorted(
        {element['annee_academique'] for element in elements_ues
         if element['annee_academique']}, key=_cle_annee)
    if len(annees) > 1:
        periode = f"{_libelle_annee(annees[0])} a {_libelle_annee(annees[-1])}"
    else:
        periode = _libelle_annee(annees[0]) if annees else None
    # « NOM PRÉNOM (matricule) » d'un seul tenant : deux séparateurs d'affilée
    # (« NOM - (matricule) ») se liraient mal.
    identite = etudiant.noms
    if etudiant.numero_etudiant:
        identite = f"{identite} ({etudiant.numero_etudiant})"
    parties = ['UE a reprendre', identite, etudiant.promotion.nom]
    if periode:
        parties.append(periode)
    nom_fichier = ' - '.join(parties) + '.pdf'
    # `as_attachment=False` : le PDF s'ouvre dans l'onglet (donc
    # immédiatement imprimable) au lieu d'être téléchargé — c'est un
    # document de travail à remettre à l'étudiant, pas une archive.
    return FileResponse(
        tampon, as_attachment=False, content_type='application/pdf',
        filename=nom_fichier)


@login_required
def etudiant_attestation_pdf(request, pk, from_palmares=False):
    """Génère l'attestation selon le modèle officiel ESFORCA fourni."""
    import base64
    import re
    from xml.sax.saxutils import escape

    from django.template.loader import get_template
    from django.utils import timezone
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image, Paragraph, SimpleDocTemplate,
                                    Spacer, Table, TableStyle)

    if from_palmares:
        derniere_ligne = get_object_or_404(
            GrilleEtudiant.objects.select_related(
                'etudiant__promotion__mention__filiere',
                'grille__promotion__mention__filiere'),
            pk=pk)
        if derniere_ligne.etudiant_id:
            etudiant = derniere_ligne.etudiant
        else:
            # Une ligne archivée conserve le nom et les résultats, mais
            # n'a pas forcément de fiche avec matricule ou état civil.
            # On utilise un objet temporaire pour produire l'attestation
            # sans créer de fiche étudiant artificielle en base.
            etudiant = Etudiant(
                noms=derniere_ligne.nom_affiche,
                promotion=derniere_ligne.grille.promotion)
    else:
        etudiant = get_object_or_404(
            Etudiant.objects.select_related(
                'promotion__mention__filiere'), pk=pk)
        derniere_ligne = (GrilleEtudiant.objects
                          .filter(etudiant=etudiant)
                          .select_related(
                              'grille',
                              'grille__promotion__mention__filiere')
                          .order_by('-grille__annee_academique',
                                    '-grille__id', '-pk')
                          .first())

    promotion_certifiee = (
        derniere_ligne.grille.promotion
        if derniere_ligne and derniere_ligne.grille.promotion_id
        else etudiant.promotion)
    mention_obj = promotion_certifiee.mention if promotion_certifiee else None
    filiere_obj = mention_obj.filiere if mention_obj else None
    filiere = filiere_obj.nom if filiere_obj else '—'
    # Le modèle de données stocke souvent « Licence en X », alors que
    # l'attestation emploie « cycle de Licence en X ».
    for prefixe in ('Licence en ', 'Licence de ', 'Licence '):
        if filiere.lower().startswith(prefixe.lower()):
            filiere = filiere[len(prefixe):]
            break
    option = mention_obj.nom if mention_obj else (promotion_certifiee.nom
                                                   if promotion_certifiee
                                                   else '—')
    nom_promotion = promotion_certifiee.nom if promotion_certifiee else ''
    cycle = 'Licence'
    annee_academique = (
        derniere_ligne.grille.annee_academique
        if derniere_ligne and derniere_ligne.grille.annee_academique
        else '——————————')
    decision = derniere_ligne.decision if derniere_ligne else ''

    attestation = None
    if etudiant.pk:
        try:
            attestation = Attestation.objects.get(etudiant=etudiant)
        except Attestation.DoesNotExist:
            attestation = Attestation.objects.create(etudiant=etudiant)

    tampon = BytesIO()
    doc = SimpleDocTemplate(
        tampon, pagesize=A4,
        leftMargin=24 * mm, rightMargin=24 * mm,
        topMargin=27 * mm, bottomMargin=27 * mm,
        title=f"Attestation d'authentification - {etudiant.noms}")

    def dessiner_cadre(canvas, document):
        """Cadre géométrique inspiré de la bordure du document de référence."""
        del document
        largeur, hauteur = A4
        canvas.saveState()
        canvas.setStrokeColor(colors.black)
        for retrait, epaisseur in ((7 * mm, 1.1), (9 * mm, 0.7),
                                   (11 * mm, 1.1), (13 * mm, 0.5)):
            canvas.setLineWidth(epaisseur)
            canvas.rect(retrait, retrait, largeur - 2 * retrait,
                        hauteur - 2 * retrait)

        def losange(x, y, rayon=3 * mm):
            chemin = canvas.beginPath()
            chemin.moveTo(x, y + rayon)
            chemin.lineTo(x + rayon, y)
            chemin.lineTo(x, y - rayon)
            chemin.lineTo(x - rayon, y)
            chemin.close()
            canvas.drawPath(chemin, stroke=1, fill=0)

        canvas.setLineWidth(0.8)
        pas = 11 * mm
        x = 18 * mm
        while x < largeur - 18 * mm:
            losange(x, 10 * mm)
            losange(x, hauteur - 10 * mm)
            x += pas
        y = 20 * mm
        while y < hauteur - 20 * mm:
            losange(10 * mm, y)
            losange(largeur - 10 * mm, y)
            y += pas
        canvas.restoreState()

    styles = getSampleStyleSheet()
    noir = colors.black
    style_ecole = ParagraphStyle(
        'AttestationEcole', parent=styles['Normal'],
        fontName='Times-Roman', fontSize=14, leading=17, alignment=1,
        textColor=noir)
    style_sous_titre = ParagraphStyle(
        'AttestationSousTitre', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=13, leading=16, alignment=1,
        textColor=noir)
    style_entete = ParagraphStyle(
        'AttestationEntete', parent=styles['Normal'],
        fontName='Helvetica', fontSize=10, leading=13, alignment=1,
        textColor=noir)
    style_sga = ParagraphStyle(
        'AttestationSGA', parent=styles['Normal'],
        fontName='Times-BoldItalic', fontSize=13, leading=16, alignment=1,
        textColor=noir)
    style_titre = ParagraphStyle(
        'AttestationTitre', parent=styles['Normal'],
        fontName='Times-Bold', fontSize=12, leading=15, alignment=1,
        textColor=noir)
    style_corps = ParagraphStyle(
        'AttestationCorps', parent=styles['Normal'],
        fontName='Times-Roman', fontSize=14, leading=21, alignment=4,
        leftIndent=0, firstLineIndent=17 * mm,
        spaceAfter=13, textColor=noir)
    style_fin = ParagraphStyle(
        'AttestationFin', parent=styles['Normal'],
        fontName='Times-Roman', fontSize=14, leading=21, alignment=4,
        leftIndent=0, firstLineIndent=17 * mm,
        spaceAfter=0, textColor=noir)
    style_date = ParagraphStyle(
        'AttestationDate', parent=styles['Normal'],
        fontName='Helvetica', fontSize=11, leading=15, alignment=2,
        textColor=noir)
    style_signature = ParagraphStyle(
        'AttestationSignature', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=11, leading=16, alignment=2,
        textColor=noir)

    # Logo embarqué dans le même en-tête officiel que les relevés.
    source_entete = get_template(
        'app/partials/_entete_officiel.html').template.source
    match_logo = re.search(r'data:image/png;base64,([A-Za-z0-9+/=]+)',
                           source_entete)
    logo = None
    if match_logo:
        donnees_logo = base64.b64decode(match_logo.group(1))
        hauteur_logo = 17 * mm
        largeur_logo = hauteur_logo * 0.943
        logo = Image(BytesIO(donnees_logo), width=largeur_logo,
                     height=hauteur_logo)

    mentions_entete = [
        Paragraph('Ecole Supérieure de Formation des Cadres', style_ecole),
        Paragraph('<b>E.S.FOR.CA / (ex. Pigier)</b>', style_sous_titre),
        Spacer(1, 8 * mm),
        Paragraph('Décret d’agrément N° 06/0106 du 12 juin 2006.',
                  style_entete),
        Paragraph('03, avenue Comité urbain&nbsp;&nbsp; C/ Gombe',
                  style_entete),
    ]
    if logo:
        entete = Table([[logo, mentions_entete], ['', '']],
                       colWidths=[26 * mm, 136 * mm],
                       rowHeights=[29 * mm, 2 * mm])
    else:
        entete = Table([[mentions_entete]], colWidths=[162 * mm])
    entete.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('LINEBELOW', (0, 0), (-1, 0), 1.2, noir),
        ('LINEBELOW', (0, -1), (-1, -1), 0.6, noir),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))

    elements = [entete, Spacer(1, 7 * mm),
                Paragraph('Secrétariat Général Académique', style_sga),
                Spacer(1, 7 * mm)]
    date_delivrance = timezone.localdate()
    annee_delivrance = date_delivrance.year
    numero = escape(attestation.numero or '…….') if attestation else '…….'
    elements.extend([
        Paragraph(
            f'<u>ATTESTATION D’AUTHENTIFICATION N° {numero} / '
            f'{annee_delivrance}</u>', style_titre),
        Spacer(1, 8 * mm),
    ])

    mois_fr = ('janvier', 'février', 'mars', 'avril', 'mai', 'juin',
               'juillet', 'août', 'septembre', 'octobre', 'novembre',
               'décembre')
    naissance = (
        f'{etudiant.date_naissance.day} '
        f'{mois_fr[etudiant.date_naissance.month - 1]} '
        f'{etudiant.date_naissance.year}'
        if etudiant.date_naissance else '——————————')
    lieu_naissance = escape(etudiant.lieu_naissance or '——————————')
    nom = escape(etudiant.noms)
    annee = escape(annee_academique)
    filiere = escape(filiere)
    option = escape(option)
    if decision == 'V':
        suite_certification = (
            f'a suivi régulièrement et terminé avec <b>SATISFACTION</b> '
            f'son cycle de <b>{escape(cycle)}</b> en '
            f'<b>{filiere}</b> option : <b>{option}</b> au cours de '
            f'l’année académique <b>{annee}</b>.')
    else:
        suite_certification = (
            f'a suivi régulièrement les enseignements du cycle de '
            f'<b>{escape(cycle)}</b> en <b>{filiere}</b> option : '
            f'<b>{option}</b> au cours de l’année académique '
            f'<b>{annee}</b>.')

    elements.extend([
        Paragraph(
            'Je soussigné Emmanuel MUSUYI MUKADI, Secrétaire Général '
            'Académique de l’Ecole supérieure de formation des '
            'cadres, l’E.S.FOR.CA (Ex Pigier), atteste par la présente que '
            f'le (la) nommé(e) <b>{nom}</b>, né(e) à '
            f'<b>{lieu_naissance}</b>, le <b>{naissance}</b> '
            f'{suite_certification}', style_corps),
        Paragraph(
            'La présente lui est délivrée pour servir et faire valoir ce '
            'que de droit en attendant l’homologation de son diplôme par '
            'les autorités de l’Enseignement Supérieur et Universitaire.',
            style_fin),
        Spacer(1, 20 * mm),
        Paragraph(
            f'Fait à Kinshasa, le {date_delivrance.day} '
            f'{mois_fr[date_delivrance.month - 1].capitalize()} '
            f'{date_delivrance.year}.', style_date),
        Spacer(1, 7 * mm),
        Paragraph('Le Secrétaire Général Académique', style_signature),
        Spacer(1, 4 * mm),
        Paragraph('Prof. EMMANUEL MUSUYI MUKADI.', style_signature),
    ])

    doc.build(elements, onFirstPage=dessiner_cadre,
              onLaterPages=dessiner_cadre)
    tampon.seek(0)
    nom_fichier = (f"attestation-{slugify(etudiant.noms)}"
                   f"-{etudiant.numero_etudiant or 'sans-matricule'}.pdf")
    return FileResponse(
        tampon, as_attachment=False, content_type='application/pdf',
        filename=nom_fichier)


def session_grille_apercu(request, pk, grille_pk):
    """Aperçu plein écran d'une grille de délibération (sans sidebar).

    L'onglet « Grilles » du détail de session liste les promotions dotées
    d'une grille ; un clic ouvre ici le tableau complet de la promotion —
    notes sans décimale superflue, moyennes et délibération — dans un gabarit
    autonome (pas d'héritage de `base.html`, donc pas de sidebar).
    """
    session = get_object_or_404(Session, pk=pk)
    grille = get_object_or_404(
        Grille.objects.select_related('promotion', 'session'),
        pk=grille_pk, session=session)
    return render(request, 'app/grille_apercu.html', {
        'session': session,
        **_donnees_grille(grille),
    })


@login_required
def session_grille_retirer(request, pk, grille_pk):
    """Retire la grille d'une promotion de la session (POST uniquement).

    La suppression cascade vers les UE, les lignes étudiants et les notes.
    Le GET est refusé : retirer une grille délibérée doit être un geste
    explicite, jamais un crawler ni un préchargement de lien.
    """
    session = get_object_or_404(Session, pk=pk)
    grille = get_object_or_404(
        Grille, pk=grille_pk, session=session)
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    promotion_nom = grille.promotion.nom
    grille.delete()
    messages.success(
        request,
        f"La grille de {promotion_nom} a été retirée de la session "
        f"« {session.nom} ».")
    return redirect('session_detail', pk=pk)


@login_required
def promotion_grille_apercu(request, pk, grille_pk):
    """Aperçu plein écran d'une grille, depuis la fiche de la promotion.

    Même gabarit autonome que l'aperçu d'une session (pas de sidebar), mais
    l'accès passe par la promotion : une grille peut exister sans être
    rattachée à une session (le lien de session est facultatif à l'import).
    """
    promotion = get_object_or_404(Promotion, pk=pk)
    grille = get_object_or_404(
        Grille.objects.select_related('promotion', 'session'),
        pk=grille_pk, promotion=promotion)
    return render(request, 'app/grille_apercu.html', {
        'session': grille.session,
        'promotion': promotion,
        **_donnees_grille(grille),
    })


@login_required
def promotion_grille_retirer(request, pk, grille_pk):
    """Retire (supprime) une grille depuis la fiche de la promotion.

    Suppression en cascade vers les UE, les lignes étudiants et les notes.
    Le GET est refusé, comme pour le retrait depuis une session : retirer une
    grille délibérée doit rester un geste explicite.
    """
    promotion = get_object_or_404(Promotion, pk=pk)
    grille = get_object_or_404(Grille, pk=grille_pk, promotion=promotion)
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    annee = grille.annee_academique
    grille.delete()
    messages.success(
        request, f'La grille {annee} de {promotion.nom} a été retirée.')
    return redirect('promotion_detail', pk=pk)


def promotion_grille_synchroniser_notes(request, pk, grille_pk):
    """Synchroniser les notes de la grille vers les inscriptions."""
    from django.contrib.auth.decorators import login_required
    from django.contrib.messages.views import SuccessMessageMixin
    from django.shortcuts import get_object_or_404, redirect
    from django.contrib import messages
    
    grille = get_object_or_404(Grille, pk=grille_pk)
    promotion = grille.promotion
    user_role = get_user_role(request.user)
    
    if user_role != UserRole.ADMIN:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied
    
    # Récupérer toutes les inscriptions de la promotion
    inscriptions = Inscription.objects.filter(etudiant__promotion=promotion)
    compte = 0
    
    with transaction.atomic():
        for inscription in inscriptions:
            etudiant = inscription.etudiant
            # Chercher la grille correspondante pour cet étudiant
            grilles = inscription.examen.session.grilles.filter(promotion=etudiant.promotion)
            if grilles.exists():
                g = grilles.first()
                # Vérifier si l'étudiant est dans la grille
                grilleetudiant = g.lignes.filter(etudiant=etudiant).first()
                if grilleetudiant:
                    # Pour chaque UE de la grille, copier la note vers l'inscription
                    ues = g.ues.all()
                    for grilleue in ues:
                        grillenote = g.notes.filter(ue=grilleue).first()
                        if grillenote and grillenote.note is not None:
                            inscription.note = grillenote.note
                            inscription.save(update_fields=['note'])
                            compte += 1
    
    messages.success(request, f'{compte} note(s) synchronisée(s) depuis la grille vers inscription.')
    return redirect('promotion_grille_apercu', pk=pk, grille_pk=grille_pk)


@login_required
def promotion_generer_cours(request, pk):
    """Génère les cours d'une promotion à partir de ses grilles de délibération.

    Chaque intitulé d'UE (`GrilleUE.intitule`) des grilles de la promotion
    donne lieu à la création d'un cours rattaché à la promotion, s'il
    n'existe pas déjà. L'opération est idempotente : la relancer ne duplique
    rien. Réservée aux gestionnaires (`is_staff`).
    """
    if not request.user.is_staff:
        raise PermissionDenied
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    promotion = get_object_or_404(Promotion, pk=pk)
    intitules = (GrilleUE.objects
                 .filter(grille__promotion=promotion)
                 .exclude(intitule='')
                 .values_list('intitule', flat=True)
                 .distinct()
                 .order_by('intitule'))
    cree = 0
    deja_existant = 0
    with transaction.atomic():
        for intitule in intitules:
            _, created = Cours.objects.get_or_create(
                promotion=promotion, nom=intitule,
                defaults={'coefficient': 1})
            if created:
                cree += 1
            else:
                deja_existant += 1
    if cree:
        messages.success(
            request,
            f"{cree} cours créé{'s' if cree > 1 else ''} pour « {promotion.nom} »"
            + (f" ({deja_existant} déjà existant{'s' if deja_existant > 1 else ''})"
               if deja_existant else ""))
    elif deja_existant:
        messages.info(
            request,
            f"Aucun nouveau cours : tous les cours des grilles de « {promotion.nom} » "
            "existent déjà.")
    else:
        messages.warning(
            request,
            f"Aucune UE trouvée dans les grilles de « {promotion.nom} » : "
            "rien à générer.")
    return redirect('promotion_detail', pk=pk)


@login_required
def promotion_generer_etudiants(request, pk):
    """Crée les étudiants d'une promotion à partir de ses grilles de délibération.

    Pour chaque ligne ``GrilleEtudiant`` des grilles de la promotion qui n'est
    pas encore liée à un ``Etudiant``, cette vue :

    1. crée l'étudiant (noms, promotion) — son numéro étudiant est généré
       automatiquement par ``Etudiant.save()`` ;
    2. relie la ligne de grille à l'étudiant créé ;
    3. inscrit l'étape de parcours dans ``HistoriquePromotion`` (promotion,
       année académique de la grille, grille elle-même).

    L'opération est idempotente : une ligne déjà liée n'est pas retraite.
    Réservée aux gestionnaires (``is_staff``).
    """
    if not request.user.is_staff:
        raise PermissionDenied
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    promotion = get_object_or_404(Promotion, pk=pk)
    lignes = (GrilleEtudiant.objects
              .filter(grille__promotion=promotion, etudiant__isnull=True)
              .select_related('grille'))
    cree = 0
    deja_lie = 0
    with transaction.atomic():
        for ligne in lignes:
            etudiant = Etudiant.objects.create(
                noms=ligne.noms, promotion=promotion)
            ligne.etudiant = etudiant
            ligne.save(update_fields=['etudiant'])
            HistoriquePromotion.enregistrer(
                etudiant, promotion, ligne.grille.annee_academique,
                ligne.grille)
            cree += 1
    total_lignes = GrilleEtudiant.objects.filter(
        grille__promotion=promotion).count()
    deja_lie = total_lignes - cree
    if cree:
        messages.success(
            request,
            f"{cree} étudiant{'s' if cree > 1 else ''} créé{'s' if cree > 1 else ''} "
            f"pour « {promotion.nom} »"
            + (f" ({deja_lie} déjà lié{'s' if deja_lie > 1 else ''})"
               if deja_lie else ""))
    elif deja_lie:
        messages.info(
            request,
            f"Aucun nouvel étudiant : toutes les lignes des grilles de "
            f"« {promotion.nom} » sont déjà liées à un étudiant.")
    else:
        messages.warning(
            request,
            f"Aucune ligne d'étudiant trouvée dans les grilles de "
            f"« {promotion.nom} » : rien à générer.")
    return redirect('promotion_detail', pk=pk)


class SessionCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Session
    form_class = SessionForm
    template_name = "app/session_form.html"
    success_url = reverse_lazy("session_list")
    success_message = "La session « %(nom)s » a été créée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class SessionUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Session
    form_class = SessionForm
    template_name = "app/session_form.html"
    success_url = reverse_lazy("session_list")
    success_message = "La session « %(nom)s » a été modifiée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class SessionDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Session
    template_name = "app/session_confirm_delete.html"
    success_url = reverse_lazy("session_list")
    success_message = "La session « %(object)s » a été supprimée."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        if utilisateur_est_enseignant(self.request):
            enseignant = enseignant_connecte(self.request)
            return (Session.objects.filter(examens__cours__enseignant=enseignant)
                    .distinct()) if enseignant else Session.objects.none()
        return super().get_queryset()


@login_required
def session_definir_active(request, pk):
    """Marque une session comme « session en cours » (une seule à la fois).

    Simple bascule : le premier POST active la session (et désactive les
    autres via Session.save), le suivant retire la mention.
    """
    refuser_enseignant(request)
    session = get_object_or_404(Session, pk=pk)
    if request.method == 'POST':
        session.est_active = not session.est_active
        session.save()
        if session.est_active:
            messages.success(
                request,
                f"La session « {session.nom} » est désormais la session en cours.")
        else:
            messages.info(
                request,
                f"La session « {session.nom} » n'est plus marquée "
                "comme session en cours.")
    return redirect('session_list')


# --- CRUD COURS ---
class CoursListView(SafePaginationMixin, ListView):
    """Liste des cours, filtrable par recherche, promotion et enseignant."""
    model = Cours
    template_name = "app/cours_list.html"
    context_object_name = "cours_list"
    paginate_by = 25

    def get_queryset(self):
        qs = cours_accessible_par_enseignant(
            Cours.objects.select_related('enseignant', 'promotion'), self.request)
        params = self.request.GET
        self.filters = {}

        q = params.get('q', '').strip()
        if q:
            qs = qs.filter(nom__icontains=q)
            self.filters['q'] = q

        promo = params.get('promotion', '').strip()
        if promo.isdigit():
            qs = qs.filter(promotion__pk=promo)
            self.filters['promotion'] = int(promo)

        ens = params.get('enseignant', '').strip()
        if ens.isdigit():
            qs = qs.filter(enseignant__pk=ens)
            self.filters['enseignant'] = int(ens)

        return qs.order_by('promotion__nom', 'nom')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Options des filtres : uniquement les valeurs réellement utilisées
        context['filter_promotions'] = (promotion_accessible_par_enseignant(Promotion.objects
                                        .filter(cours__isnull=False)
                                        .distinct().order_by('nom'), self.request))
        context['filter_enseignants'] = (Enseignant.objects
                                         .filter(cours__isnull=False)
                                         .distinct().order_by('noms'))
        context['filters'] = self.filters
        context['total_cours'] = cours_accessible_par_enseignant(
            Cours.objects.all(), self.request).count()
        return context


class CoursCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    model = Cours
    form_class = CoursForm
    template_name = "app/cours_form.html"
    success_url = reverse_lazy("cours_list")
    success_message = "Le cours « %(nom)s » a été créé."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class CoursUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Cours
    form_class = CoursForm
    template_name = "app/cours_form.html"
    success_url = reverse_lazy("cours_list")
    success_message = "Le cours « %(nom)s » a été modifié."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


class CoursDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Cours
    template_name = "app/cours_confirm_delete.html"
    success_url = reverse_lazy("cours_list")
    success_message = "Le cours « %(object)s » a été supprimé."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)


# --- CRUD EXAMEN ---
class ExamenListView(SafePaginationMixin, ListView):
    """Liste des examens, filtrable par recherche, promotion, enseignant et session."""
    model = Examen
    template_name = "app/examen_list.html"
    context_object_name = "examens"
    paginate_by = 25

    def get_queryset(self):
        qs = (Examen.objects
              .select_related('cours__promotion', 'cours__enseignant', 'session')
              .annotate(nb_inscriptions=Count('inscriptions', distinct=True)))
        qs = examen_accessible_par_enseignant(qs, self.request)
        params = self.request.GET
        self.filters = {}
        self.tri = params.get('tri', 'cours').strip() or 'cours'

        q = params.get('q', '').strip()
        if q:
            qs = qs.filter(Q(cours__nom__icontains=q)
                           | Q(cours__promotion__nom__icontains=q)
                           | Q(cours__enseignant__noms__icontains=q)
                           | Q(session__nom__icontains=q))
            self.filters['q'] = q

        promo = params.get('promotion', '').strip()
        if promo.isdigit():
            qs = qs.filter(cours__promotion__pk=promo)
            self.filters['promotion'] = int(promo)

        ens = params.get('enseignant', '').strip()
        if ens.isdigit():
            qs = qs.filter(cours__enseignant__pk=ens)
            self.filters['enseignant'] = int(ens)

        # Session : par défaut, la liste est limitée à la session en cours
        # (si elle existe) ; « 0 » affiche toutes les sessions ; « en-cours »
        # restreint explicitement à la session active. Les attributs exposés
        # au template servent à la sélection du filtre et au bandeau d'info.
        self.session_active = Session.objects.filter(est_active=True).first()
        self.session_defaut = False
        self.session_choisie = False
        session = params.get('session', '').strip()
        if session == '0':
            self.filters['session'] = 'toutes'
        elif session == 'en-cours':
            qs = qs.filter(session=self.session_active)
            self.session_choisie = True
        elif session.isdigit():
            qs = qs.filter(session__pk=session)
            self.filters['session'] = int(session)
        elif self.session_active and not ens:
            qs = qs.filter(session=self.session_active)
            self.session_defaut = True

        statut = params.get('statut', '').strip()
        if statut == 'note':
            qs = qs.filter(est_note=True)
            self.filters['statut'] = 'note'
        elif statut == 'non-note':
            qs = qs.filter(est_note=False)
            self.filters['statut'] = 'non-note'
        elif statut == 'a-venir':
            qs = qs.filter(date_examen__gte=timezone.now())
            self.filters['statut'] = 'a-venir'

        tris_autorises = {
            'cours': ('cours__nom', 'date_examen'),
            '-cours': ('-cours__nom', '-date_examen'),
            'promotion': ('cours__promotion__nom', 'cours__nom', 'date_examen'),
            '-promotion': ('-cours__promotion__nom', '-cours__nom', '-date_examen'),
            'session': ('session__nom', 'cours__nom', 'date_examen'),
            '-session': ('-session__nom', '-cours__nom', '-date_examen'),
            'date': ('date_examen', 'cours__nom'),
            '-date': ('-date_examen', '-cours__nom'),
        }
        if self.tri not in tris_autorises:
            self.tri = 'cours'
        self.filters['tri'] = self.tri
        return qs.order_by(*tris_autorises[self.tri])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Logique d'accès à la page Examens (filtres, tri, etc.)
        context['is_teacher'] = utilisateur_est_enseignant(self.request)
        # Statistiques d'en-tête : total, notés, en attente, à venir
        # (une seule requête d'agrégation, indépendante des filtres).
        qs_stats = examen_accessible_par_enseignant(
            Examen.objects.all(), self.request)
        if utilisateur_est_enseignant(self.request) and self.session_active:
            qs_stats = qs_stats.filter(session=self.session_active)
        context['stats_examens'] = qs_stats.aggregate(
            total=Count('id'),
            notes=Count('id', filter=Q(est_note=True)),
            en_attente=Count('id', filter=Q(est_note=False)),
            a_venir=Count('id', filter=Q(date_examen__gte=timezone.now())),
        )
        # Options des filtres : uniquement les valeurs réellement utilisées
        context['filter_promotions'] = (promotion_accessible_par_enseignant(Promotion.objects
                                        .filter(cours__examens__isnull=False)
                                        .distinct().order_by('nom'), self.request))
        context['filter_enseignants'] = (Enseignant.objects
                                         .filter(cours__examens__isnull=False)
                                         .distinct().order_by('noms'))
        if utilisateur_est_enseignant(self.request):
            enseignant = enseignant_connecte(self.request)
            context['filter_enseignants'] = (Enseignant.objects.filter(pk=enseignant.pk)
                                             if enseignant else Enseignant.objects.none())
        context['filter_sessions'] = (Session.objects
                                      .filter(examens__isnull=False)
                                      .distinct().order_by('date_debut', 'nom'))
        context['filters'] = self.filters
        # Chaîne de requête sans « tri » ni « page », pour les liens de tri
        # qui conservent les filtres courants.
        params = self.request.GET.copy()
        params.pop('tri', None)
        params.pop('page', None)
        context['base_qs'] = params.urlencode()
        context['tri'] = self.tri
        qs_total = examen_accessible_par_enseignant(
            Examen.objects.all(), self.request)
        if utilisateur_est_enseignant(self.request) and self.session_active:
            qs_total = qs_total.filter(session=self.session_active)
        context['total_examens'] = qs_total.count()
        context['session_active'] = getattr(self, 'session_active', None)
        context['session_defaut'] = getattr(self, 'session_defaut', False)
        context['session_choisie'] = getattr(self, 'session_choisie', False)
        return context


class ExamenCreateView(LoginRequiredMixin, SuccessMessageMixin, CreateView):
    """Aucune inscription pré-créée : la fiche de cote se construit
    dynamiquement à partir des étudiants de la promotion du cours.
    Une ligne d'inscription n'est créée en base que lorsqu'une note est saisie.
    """
    model = Examen
    form_class = ExamenForm
    template_name = "app/examen_form.html"
    success_url = reverse_lazy("examen_list")
    success_message = "L'examen a été créé."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if utilisateur_est_enseignant(self.request):
            enseignant = enseignant_connecte(self.request)
            if enseignant is not None:
                kwargs['enseignant'] = enseignant
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        cours_qs = Cours.objects.select_related('promotion', 'enseignant').order_by(
            'promotion__nom', 'nom'
        )
        if utilisateur_est_enseignant(self.request):
            enseignant = enseignant_connecte(self.request)
            if enseignant is not None:
                cours_qs = cours_qs.filter(enseignant=enseignant)
        ctx['cours_data'] = list(cours_qs.values_list('id', 'nom', 'promotion__nom',
                                                      'enseignant__noms'))
        return ctx


class ExamenUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Examen
    form_class = ExamenForm
    template_name = "app/examen_form.html"
    success_url = reverse_lazy("examen_list")
    success_message = "L'examen a été modifié."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return examen_accessible_par_enseignant(super().get_queryset(), self.request)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['cours_data'] = list(Cours.objects
                                 .select_related('promotion', 'enseignant')
                                 .order_by('promotion__nom', 'nom')
                                 .values_list('id', 'nom', 'promotion__nom',
                                              'enseignant__noms'))
        examen = self.object
        ctx['inscriptions'] = (examen.inscriptions
                               .select_related('etudiant')
                               .order_by('etudiant__noms'))
        ctx['inscriptibles'] = (Etudiant.objects
                                .filter(promotion=examen.cours.promotion)
                                .exclude(pk__in=examen.inscriptions
                                         .values_list('etudiant_id', flat=True))
                                .order_by('noms'))
        return ctx


class ExamenDeleteView(LoginRequiredMixin, DeleteMessageMixin, DeleteView):
    model = Examen
    template_name = "app/examen_confirm_delete.html"
    success_url = reverse_lazy("examen_list")
    success_message = "L'examen « %(object)s » a été supprimé."

    def dispatch(self, request, *args, **kwargs):
        refuser_enseignant(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return examen_accessible_par_enseignant(super().get_queryset(), self.request)


@login_required
def fiche_cote(request, pk):
    """Fiche de cote d'un examen (modèle du PDF « Fiche_ETHIQUE & DEONTOLOGIE »).

    Vue en lecture seule, destinée à être imprimée : les notes sont saisies
    manuscritement sur la fiche papier. Les étudiants sont inscrits au fur
    et à mesure (bouton « Ajouter un étudiant »), la fiche n'affiche que les
    étudiants effectivement inscrits.
    """
    examen = get_object_or_404(
        examen_accessible_par_enseignant(
        Examen.objects.select_related('cours__promotion', 'cours__enseignant', 'session'), request),
        pk=pk)
    inscriptions = (examen.inscriptions
                    .select_related('etudiant')
                    .order_by('etudiant__noms'))

    inscrits_ids = inscriptions.values_list('etudiant_id', flat=True)
    inscriptibles = (Etudiant.objects
                     .filter(promotion=examen.cours.promotion)
                     .exclude(pk__in=inscrits_ids)
                     .order_by('noms'))
    return render(request, 'app/fiche_cote.html', {
        'examen': examen,
        'inscriptions': inscriptions,
        'inscriptibles': inscriptibles,
        'titulaire': examen.cours.enseignant,
    })


@login_required
def examen_saisie_moyennes(request, pk):
    """Saisie des composantes ou d'une moyenne directe pour un examen."""
    examen = get_object_or_404(examen_accessible_par_enseignant(
        Examen.objects.select_related('cours__promotion', 'session'), request), pk=pk)
    inscriptions = (examen.inscriptions
                    .select_related('etudiant')
                    .order_by('etudiant__noms'))
    mode = request.POST.get('mode', request.GET.get('mode', 'composantes'))
    if mode not in ('composantes', 'moyenne'):
        mode = 'composantes'
    form_class = (InscriptionComposantesForm if mode == 'composantes'
                  else InscriptionMoyenneForm)
    FormSet = modelformset_factory(
        Inscription, form=form_class, extra=0)
    formset = FormSet(request.POST or None, queryset=inscriptions)

    if mode == 'moyenne':
        for form in formset.forms:
            if (form.instance.moyenne_saisie is None
                and form.instance.note is not None):
                form.initial['moyenne_saisie'] = form.instance.note

    if request.method == 'POST':
        if formset.is_valid():
            if mode == 'composantes':
                for form in formset.forms:
                    if form.has_changed():
                        inscription = form.save(commit=False)
                        inscription.moyenne_saisie = None
                        inscription.save()
            else:
                formset.save()
            messages.success(request, 'Les notes ont été enregistrées.')
            return redirect('examen_saisie_moyennes', pk=examen.pk)
        else:
            messages.error(
                request,
                "Certaines notes sont invalides : l'interrogation et le TP ne peuvent pas dépasser 5, et l'examen ne peut pas dépasser 10."
            )

    return render(request, 'app/examen_saisie_moyennes.html', {
        'examen': examen,
        'formset': formset,
        'inscriptions': inscriptions,
        'mode': mode,
    })


@login_required
def examen_inscrire(request, pk):
    """Inscrit un ou plusieurs étudiants (de la promotion du cours) à un examen.

    Les étudiants sont choisis via des cases à cocher (champ POST
    « etudiants », multiples) ; le champ « etudiant » unique reste accepté.
    « next » permet de revenir à la page d'édition plutôt qu'à la fiche.
    """
    examen = get_object_or_404(examen_accessible_par_enseignant(
        Examen.objects.select_related('cours'), request), pk=pk)
    if request.method == 'POST':
        pks = [v for v in request.POST.getlist('etudiants')
               if v.isdigit()]
        if not pks and request.POST.get('etudiant', '').isdigit():
            pks = [request.POST['etudiant']]
        if not pks:
            messages.warning(request, "Aucun étudiant sélectionné.")
            return redirect(_retour_examen(request, examen))
        existants = set(examen.inscriptions.values_list('etudiant_id', flat=True))
        candidats = (Etudiant.objects
                     .filter(pk__in=[int(v) for v in pks],
                             promotion=examen.cours.promotion)
                     .exclude(pk__in=existants))
        crees = Inscription.objects.bulk_create(
            [Inscription(examen=examen, etudiant=e) for e in candidats])
        deja = len(pks) - len(candidats)
        if crees:
            messages.success(
                request,
                f"{len(crees)} étudiant(s) ajouté(s) à la fiche de cote.")
        if deja > 0:
            messages.info(request, f"{deja} étudiant(s) figuraient déjà sur la fiche.")
        if not crees and deja == 0:
            messages.warning(request, "Aucun étudiant ajouté.")
    return redirect(_retour_examen(request, examen))


@login_required
def examen_inscrire_tous(request, pk):
    """Inscrit d'un coup tous les étudiants de la promotion du cours
    qui ne sont pas encore sur la fiche de cote."""
    examen = get_object_or_404(examen_accessible_par_enseignant(
        Examen.objects.select_related('cours__promotion'), request), pk=pk)
    if request.method == 'POST':
        existants = examen.inscriptions.values_list('etudiant_id', flat=True)
        manquants = (Etudiant.objects
                     .filter(promotion=examen.cours.promotion)
                     .exclude(pk__in=existants))
        crees = Inscription.objects.bulk_create(
            [Inscription(examen=examen, etudiant=e) for e in manquants])
        if crees:
            messages.success(
                request,
                f"{len(crees)} étudiant(s) de la promotion "
                f"« {examen.cours.promotion.nom} » ajouté(s) à la fiche.")
        else:
            messages.info(request, "Tous les étudiants de la promotion figurent déjà sur la fiche.")
    return redirect(_retour_examen(request, examen))


@login_required
def examen_desinscrire(request, pk, inscription_pk):
    """Retire un étudiant d'une fiche de cote (supprime aussi ses notes)."""
    examen = get_object_or_404(examen_accessible_par_enseignant(Examen.objects.all(), request), pk=pk)
    if request.method == 'POST':
        inscription = get_object_or_404(Inscription, pk=inscription_pk,
                                        examen=examen)
        nom = str(inscription.etudiant)
        inscription.delete()
        messages.success(request, f"{nom} a été retiré de la fiche de cote.")
    return redirect(_retour_examen(request, examen))


def _retour_examen(request, examen):
    """Page de retour après inscription/désinscription : fiche par défaut,
    page d'édition si « next » pointe dessus (évite toute redirection ouverte)."""
    nxt = request.POST.get('next', '')
    if nxt.startswith(f'/examens/{examen.pk}/edit/'):
        return nxt
    return f'/examens/{examen.pk}/fiche/'


@login_required
def examen_marquer_notee(request, pk):
    """Signale qu'un examen est noté (ou retire cette mention), depuis la liste.

    Une simple bascule : le premier POST coche « est_note », le suivant le
    décoche. « next » (envoyé par le formulaire de la liste) permet de revenir
    sur la même page en conservant filtres, tri et pagination ; toute valeur
    ne commençant pas par « /examens/ » (redirection ouverte) est ignorée.
    """
    examen = get_object_or_404(examen_accessible_par_enseignant(Examen.objects.all(), request), pk=pk)
    if request.method == 'POST':
        examen.est_note = not examen.est_note
        examen.save(update_fields=['est_note'])
        libelle = f"l'examen « {examen.cours.nom} » ({examen.session})"
        if examen.est_note:
            messages.success(request, f"{libelle} a été signalé comme noté.")
        else:
            messages.info(request, f"{libelle} n'est plus marqué comme noté.")
        nxt = request.POST.get('next', '')
        if nxt.startswith('/examens/'):
            return HttpResponseRedirect(nxt)
    return redirect('examen_list')


def examen_non_notes_impression(request):
    """Page imprimable : liste des cours (examens) dont les copies ne sont
    pas encore corrigées (est_note=False), tous confondus, triés par
    enseignant (noms), les cours sans titulaire en dernier.

    Document de suivi pour le secrétariat / chef de département : tableau
    compact, total et zone de signature, conçu pour l'impression (même
    démarche que la fiche de cote).
    """
    examens = (Examen.objects
               .select_related('cours__promotion', 'cours__enseignant', 'session')
               .filter(est_note=False)
               .order_by(F('cours__enseignant__noms').asc(nulls_last=True),
                         'cours__nom', 'cours__promotion__nom'))
    return render(request, 'app/examen_non_notes_print.html',
                  {'examens': examens, 'total': examens.count()})


@login_required
def import_excel_template(request):
    refuser_enseignant(request)
    """Télécharge un modèle vierge pour un import tabulaire."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    templates = {
        'etudiants': ('modele_etudiants.xlsx', 'Étudiants',
                      ['Noms', 'Matricule', 'Email', 'Promotion'],
                      [30, 20, 34, 24]),
        'enseignants': ('modele_enseignants.xlsx', 'Enseignants',
                        ['Noms', 'Email'], [30, 34]),
        'cours': ('modele_cours.xlsx', 'Cours',
                  ['Cours', 'Promotion', 'Enseignant', 'Coefficient'],
                  [36, 24, 30, 16]),
    }
    template = templates.get(request.GET.get('type'))
    if template is None:
        raise Http404('Aucun modèle Excel disponible pour ce type d’import.')

    filename, sheet_title, headers, widths = template
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet_title
    worksheet.append(headers)
    for cell in worksheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='24566A')
        cell.alignment = Alignment(vertical='center')
    worksheet.row_dimensions[1].height = 24
    worksheet.freeze_panes = 'A2'
    worksheet.auto_filter.ref = f'A1:{get_column_letter(len(headers))}1'
    for index, width in enumerate(widths, start=1):
        worksheet.column_dimensions[get_column_letter(index)].width = width

    fichier = BytesIO()
    workbook.save(fichier)
    fichier.seek(0)
    return FileResponse(
        fichier, as_attachment=True, filename=filename,
        content_type=(
            'application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.sheet'))


@login_required
def import_excel_view(request):
    """Vue pour l'importation de fichiers Excel (Étudiants, Enseignants, Cours,
    Grilles de délibération)."""
    refuser_enseignant(request)
    type_param = request.GET.get('type', 'etudiants')
    if type_param not in ['etudiants', 'enseignants', 'cours', 'grilles']:
        type_param = 'etudiants'

    resultats = None

    if request.method == 'POST':
        form = ExcelImportForm(request.POST, request.FILES)
        if form.is_valid():
            type_import = form.cleaned_data['type_import']
            fichier = form.cleaned_data['fichier_excel']
            promotion = form.cleaned_data.get('promotion')
            promo_id = promotion.pk if promotion else None

            if type_import == 'etudiants':
                res = import_etudiants_excel(fichier, default_promotion_id=promo_id)
                libelle = "étudiants"
            elif type_import == 'enseignants':
                res = import_enseignants_excel(fichier)
                libelle = "enseignants"
            elif type_import == 'cours':
                res = import_cours_excel(fichier, default_promotion_id=promo_id)
                libelle = "cours"
            elif type_import == 'grilles':
                # Une grille est rattachée à *une* promotion et, si elle est
                # fournie, à *une* session : c'est ce lien qui l'affiche dans
                # le détail de la session. L'année saisie prime sur celle lue
                # dans le titre du fichier (cas des grilles d'années
                # antérieures, ex. L1 2024-2025 des actuels L2).
                annee = (form.cleaned_data.get('annee_academique') or '').strip()
                res = import_grille_excel(
                    fichier, promotion, form.cleaned_data.get('session'),
                    annee_academique=annee or None)
                libelle = "grilles"
            else:
                res = {'success': False, 'created': 0, 'updated': 0, 'skipped': 0, 'errors': ["Type d'import invalide."]}
                libelle = "éléments"

            resultats = res
            if res['success']:
                if type_import == 'grilles':
                    msg = (f"Import de la grille {promotion} terminé : "
                           f"{res['nb_ue']} UE, {res['nb_lignes']} étudiant(s), "
                           f"{res['nb_notes']} note(s)")
                    msg += (". Grille mise à jour." if res['updated']
                            else ". Nouvelle grille enregistrée.")
                    if res.get('rattaches_hors_promotion'):
                        # Grille d'une année antérieure importée après le passage
                        # en promotion supérieure : ces lignes alimentent
                        # l'historique des années antérieures des fiches actuelles.
                        msg += (f" ({res['rattaches_hors_promotion']} ligne(s) "
                                "rattachée(s) à des fiches d'une autre "
                                "promotion — historique des années antérieures).")
                    if res.get('archivees'):
                        # Cohorte passée : lignes archivées telles quelles,
                        # sans fiche rattachée ni étape de parcours.
                        msg += (f" ({res['archivees']} ligne(s) archivée(s) "
                                "sans rattachement — cohorte d'une année "
                                "antérieure).")
                else:
                    msg = f"Import {libelle} terminé : {res['created']} créé(s), {res['updated']} mis à jour, {res['skipped']} ignoré(s)."
                if res['errors']:
                    msg += f" ({len(res['errors'])} avertissement(s)/erreur(s))."
                    messages.warning(request, msg)
                else:
                    messages.success(request, msg)
            else:
                messages.error(request, f"Erreur lors de l'import : {', '.join(res['errors'])}")

            type_param = type_import
    else:
        initial = {'type_import': type_param}
        # Arrivée depuis le détail d'une session ou d'une promotion :
        # la grille est pré-ciblée sur ce contexte.
        session_id = request.GET.get('session')
        if session_id:
            initial['session'] = session_id
        promotion_id = request.GET.get('promotion')
        if promotion_id:
            initial['promotion'] = promotion_id
        form = ExcelImportForm(initial=initial)

    context = {
        'form': form,
        'type_active': type_param,
        'resultats': resultats,
        'promotions': Promotion.objects.all(),
    }
    return render(request, 'app/import_excel.html', context)


# --- DÉFENSES (PROJET TUTORÉ L3) ---

class DefenseListView(SafePaginationMixin, ListView):
    """Défenses L3 : jury affecté et cotation, par étudiant.

    Une ligne par étudiant des promotions L3 (« L3 … », même convention que
    ``Promotion.est_l3``), avec la fiche de cotation préchargée (jury en
    ``select_related`` : aucune requête N+1). Filtres GET : recherche « q »
    (nom / numéro / email), promotion L3, état du jury (complet ou non) et
    état de la cotation (sans fiche, brouillon, complète). Les cartes
    d'en-tête portent les compteurs globaux (indépendants des filtres),
    comme sur la page des examens.
    """
    model = Etudiant
    template_name = "app/defense_list.html"
    context_object_name = "etudiants"
    paginate_by = 25

    def get_queryset(self):
        qs = (Etudiant.objects
              .filter(promotion__nom__istartswith='L3')
              .select_related('promotion')
              .prefetch_related(Prefetch(
                  'cotations_tutore',
                  queryset=(CotationProjetTutore.objects
                            .select_related('directeur', 'lecteur1',
                                            'lecteur2')))))
        params = self.request.GET
        self.filters = {}

        q = params.get('q', '').strip()
        if q:
            qs = qs.filter(Q(noms__icontains=q)
                           | Q(numero_etudiant__icontains=q)
                           | Q(email__icontains=q))
            self.filters['q'] = q

        promo = params.get('promotion', '').strip()
        if promo.isdigit():
            qs = qs.filter(promotion__pk=promo)
            self.filters['promotion'] = int(promo)

        jury = params.get('jury', '').strip()
        if jury in ('complet', 'incomplet'):
            complets = set(CotationProjetTutore.objects.filter(
                etudiant__promotion__nom__istartswith='L3',
                directeur__isnull=False,
                lecteur1__isnull=False,
                lecteur2__isnull=False,
            ).values_list('etudiant_id', flat=True))
            if jury == 'complet':
                qs = qs.filter(pk__in=complets)
            else:
                qs = qs.exclude(pk__in=complets)
            self.filters['jury'] = jury

        cotation = params.get('cotation', '').strip()
        if cotation == 'sans':
            qs = qs.filter(cotations_tutore__isnull=True)
            self.filters['cotation'] = 'sans'
        elif cotation in ('brouillon', 'complete'):
            # `cases_renseignees` est une propriété Python (compte les notes
            # non nulles sur les 18 champs) : on partitionne les fiches en
            # une seule requête `values`, puis on filtre par ids.
            etat = {}
            for fiche in (CotationProjetTutore.objects
                          .filter(etudiant__in=qs.values('pk'))
                          .values('etudiant_id', *[
                              CotationProjetTutore.champ_de(r, m)
                              for r, *_ in CotationProjetTutore.RUBRIQUES
                              for m, _ in CotationProjetTutore.MEMBRES
                          ])):
                eid = fiche.pop('etudiant_id')
                etat[eid] = sum(1 for v in fiche.values() if v is not None)
            total_cases = (len(CotationProjetTutore.RUBRIQUES)
                           * len(CotationProjetTutore.MEMBRES))
            if cotation == 'complete':
                qs = qs.filter(pk__in=[e for e, n in etat.items()
                                       if n == total_cases])
            else:
                qs = qs.filter(pk__in=[e for e, n in etat.items()
                                       if n < total_cases])
            self.filters['cotation'] = cotation

        return qs.order_by('promotion__nom', 'noms')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Compteurs globaux (scope L3, sans les filtres) pour les cartes.
        nb_etudiants = Etudiant.objects.filter(
            promotion__nom__istartswith='L3').count()
        fiches = list(CotationProjetTutore.objects.filter(
            etudiant__promotion__nom__istartswith='L3').values(
                'directeur_id', 'lecteur1_id', 'lecteur2_id', *[
                    CotationProjetTutore.champ_de(r, m)
                    for r, *_ in CotationProjetTutore.RUBRIQUES
                    for m, _ in CotationProjetTutore.MEMBRES
                ]))
        total_cases = (len(CotationProjetTutore.RUBRIQUES)
                       * len(CotationProjetTutore.MEMBRES))
        context['stats_defenses'] = {
            'etudiants': nb_etudiants,
            'jurys_complets': sum(
                1 for f in fiches
                if f['directeur_id'] and f['lecteur1_id']
                and f['lecteur2_id']),
            'fiches': len(fiches),
            'completes': sum(
                1 for f in fiches
                if sum(1 for k, v in f.items()
                       if not k.endswith('_id') and v is not None)
                == total_cases),
        }
        # Options du filtre promotion : seules les L3 ayant des étudiants.
        context['filter_promotions'] = (Promotion.objects
                                        .filter(etudiants__isnull=False,
                                                nom__istartswith='L3')
                                        .distinct().order_by('nom'))
        context['filters'] = self.filters
        return context


# --- COTATION DU PROJET TUTORÉ (DÉFENSE L3) ---

@login_required
def cotation_tutore_saisie(request, pk):
    """Saisie de la cotation du projet tutoré (défense) d'un étudiant L3.

    Fiche unique par étudiant (contrainte d'unicité) : la vue crée si elle
    n'existe pas encore, modifie sinon — un seul et même formulaire dans les
    deux cas. Les notes acceptent la virgule française ; les totaux, le
    pourcentage et la mention sont recalculés à chaque enregistrement par le
    modèle (aucune valeur dérivée n'est stockée).
    """
    refuser_enseignant(request)
    etudiant = get_object_or_404(
        Etudiant.objects.select_related('promotion'), pk=pk)
    fiche = (CotationProjetTutore.objects.filter(etudiant=etudiant)
             .select_related('directeur', 'lecteur1', 'lecteur2').first())
    membre_autorise = _membre_jury_autorise(request.user, fiche)
    if request.method == 'POST':
        form = CotationProjetTutoreForm(
            request.POST, instance=fiche, membre_autorise=membre_autorise)
        if form.is_valid():
            fiche = form.save(commit=False)
            fiche.etudiant = etudiant
            fiche.save()
            if membre_autorise:
                messages.success(
                    request, "Votre cotation du projet tutoré a été enregistrée.")
            else:
                messages.success(
                    request, "La cotation du projet tutoré a été enregistrée.")
            return redirect('cotation_tutore_impression', pk=etudiant.pk)
    else:
        form = CotationProjetTutoreForm(
            instance=fiche, membre_autorise=membre_autorise)
    return render(request, 'app/cotation_tutore_form.html', {
        'form': form,
        'etudiant': etudiant,
        'fiche': fiche,
        'lignes_cotation': _lignes_cotation(form),
        'membres': CotationProjetTutore.MEMBRES,
        'membre_autorise': membre_autorise,
    })


def _membre_jury_autorise(user, fiche):
    """Retourne le rôle coté par l'utilisateur, ou None pour gestionnaire."""
    if user.is_staff or user.is_superuser:
        return None
    enseignant_connecte = getattr(user, 'enseignant', None)
    if enseignant_connecte is None:
        return None
    if fiche is None:
        raise PermissionDenied(
            "La fiche doit d'abord être créée par un gestionnaire.")
    for membre, _libelle in CotationProjetTutore.MEMBRES:
        enseignant = getattr(fiche, membre, None)
        if enseignant and enseignant.pk == enseignant_connecte.pk:
            return membre
    raise PermissionDenied(
        "Votre compte n'est pas affecté au jury de cet étudiant.")


def _lignes_cotation(form):
    """Une ligne par rubrique, avec les champs BoundField des 3 membres.

    Les gabarits ne peuvent pas construire un nom de champ dynamiquement
    (« {{ form.exactitude_directeur }} » en dur × 18) : la structure est
    assemblée ici, une fois, pour la saisie comme pour l'impression (où
    `form` sera remplacé par les valeurs de la fiche).
    """
    lignes = []
    groupe_prec = None
    for cle, numero, groupe, libelle, bareme in CotationProjetTutore.RUBRIQUES:
        lignes.append({
            'numero': numero,
            'groupe': groupe,
            # En-tête de groupe affiché une seule fois (CONTENU, FORME…).
            'nouveau_groupe': groupe != groupe_prec,
            'libelle': libelle,
            'bareme': bareme,
            'champs': [
                (membre, libelle_membre, bareme[membre],
                 form[CotationProjetTutore.champ_de(cle, membre)])
                for membre, libelle_membre in CotationProjetTutore.MEMBRES
            ],
        })
        groupe_prec = groupe
    return lignes


@login_required
def cotation_tutore_impression(request, pk):
    """Fiche de cotation en lecture seule, destinée à l'impression.

    Reproduit le modèle officiel (``data/FicheMEMOIRE.docx``) : en-tête du
    jury, tableau des rubriques coté par les trois membres, total général
    /200, pourcentage et mention. Une fiche vide n'a rien à imprimer :
    on renvoie vers la saisie.
    """
    refuser_enseignant(request)
    etudiant = get_object_or_404(
        Etudiant.objects.select_related('promotion'), pk=pk)
    fiche = (CotationProjetTutore.objects.filter(etudiant=etudiant)
             .select_related('directeur', 'lecteur1', 'lecteur2').first())
    if fiche is None:
        messages.info(request,
                      "Aucune cotation du projet tutoré pour cet étudiant — "
                      "saisissez-la d'abord.")
        return redirect('cotation_tutore_saisie', pk=etudiant.pk)
    return render(request, 'app/cotation_tutore_impression.html', {
        'fiche': fiche,
        'etudiant': etudiant,
        'lignes_cotation': _lignes_valeurs(fiche),
        # Jury affecté (enseignants), dans l'ordre des colonnes du tableau.
        'jury': [
            (membre, libelle_membre,
             getattr(fiche, membre, None))
            for membre, libelle_membre in CotationProjetTutore.MEMBRES
        ],
        'membres': CotationProjetTutore.MEMBRES,
        # (clé, libellé, total obtenu ou None, maximum du barème) par membre.
        'totaux': [
            (membre, libelle_membre, fiche.total_membre(membre),
             CotationProjetTutore.TOTAL_MEMBRE[membre])
            for membre, libelle_membre in CotationProjetTutore.MEMBRES
        ],
    })


def _lignes_valeurs(fiche):
    """Une ligne par rubrique avec les notes de la fiche (impression).

    Même structure que ``_lignes_cotation`` pour la saisie, mais chaque
    cellule porte la ``valeur`` notée (None = case vide) au lieu d'un champ
    de formulaire.
    """
    lignes = []
    groupe_prec = None
    for cle, numero, groupe, libelle, bareme in CotationProjetTutore.RUBRIQUES:
        lignes.append({
            'numero': numero,
            'groupe': groupe,
            'nouveau_groupe': groupe != groupe_prec,
            'libelle': libelle,
            'bareme': bareme,
            'cases': [
                (membre, libelle_membre, bareme[membre],
                 fiche.valeur(cle, membre))
                for membre, libelle_membre in CotationProjetTutore.MEMBRES
            ],
        })
        groupe_prec = groupe
    return lignes


@login_required
def cotation_tutore_supprimer(request, pk):
    """Supprime la cotation du projet tutoré d'un étudiant (POST uniquement)."""
    refuser_enseignant(request)
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    etudiant = get_object_or_404(Etudiant, pk=pk)
    fiche = CotationProjetTutore.objects.filter(etudiant=etudiant).first()
    if fiche is None:
        messages.warning(request,
                         "Aucune cotation du projet tutoré à supprimer.")
    else:
        fiche.delete()
        messages.success(request,
                         "La cotation du projet tutoré a été supprimée.")
    return redirect('etudiant_detail', pk=etudiant.pk)


@login_required
def reglages(request):
    """Réglages : maintenance des données de l'application.

    Le bouton « Nettoyage » repère les étapes de parcours contradictoires
    (voir `HistoriquePromotion.etapes_conflictuelles`) puis les supprime.

    Sécurité : la sélection est **recalculée côté serveur** à chaque requête.
    Le formulaire n'envoie aucun identifiant — un clic ne peut donc supprimer
    que ce que la règle vient exactement de retenir, jamais une liste
    fournie par le client. La suppression est enveloppée dans une
    transaction : elle est tout ou rien.
    """
    refuser_enseignant(request)
    conflits_avant = HistoriquePromotion.etapes_conflictuelles()
    nb_avant = len(conflits_avant)
    nb_supprimes = 0
    nb_matricules_regeneres = 0

    if request.method == 'POST':
        action = request.POST.get('action', 'nettoyer_parcours')
        if action == 'regenerer_matricules':
            if get_user_role(request.user) != UserRole.ADMIN:
                raise PermissionDenied
            # Recalcule la sélection au moment de l'action. Les matricules
            # existants commençant par ET sont conservés; tous les autres
            # reçoivent le format ETU-######## déjà utilisé à la création.
            etudiants_a_renumeroter = list(
                Etudiant.objects
                .exclude(numero_etudiant__istartswith='ET')
                .order_by('pk'))
            with transaction.atomic():
                for etudiant in etudiants_a_renumeroter:
                    etudiant.numero_etudiant = generate_numero_etudiant()
                    etudiant.save(update_fields=['numero_etudiant'])
            nb_matricules_regeneres = len(etudiants_a_renumeroter)
            if nb_matricules_regeneres:
                messages.success(
                    request,
                    f'{nb_matricules_regeneres} matricule(s) régénéré(s).')
            else:
                messages.info(request,
                              'Tous les matricules commencent déjà par ET.')
        elif action == 'nettoyer_parcours' and nb_avant:
            with transaction.atomic():
                HistoriquePromotion.objects.filter(
                    pk__in=[c['etape'].pk for c in conflits_avant]).delete()
            nb_supprimes = nb_avant
            messages.success(
                request,
                "%d étape(s) de parcours contradictoire(s) supprimée(s)."
                % nb_supprimes)
        elif action == 'nettoyer_parcours':
            messages.info(request,
                          "Aucun enregistrement à nettoyer : base conforme.")
        elif action == 'synchroniser_notes':
            if get_user_role(request.user) != UserRole.ADMIN:
                raise PermissionDenied
            from app.models import Inscription, Grille, GrilleUE, GrilleEtudiant, GrilleNote
            # Récupérer toutes les inscriptions
            inscriptions = Inscription.objects.all()
            compte = 0
            for inscription in inscriptions:
                # Pour chaque inscription, trouver la grille correspondante
                # On suppose que l'étudiant et l'examen correspondent à une grille
                etudiant = inscription.etudiant
                examen = inscription.examen
                # Chercher la grille de la promotion de l'étudiant
                grilles = examen.session.grilles.filter(promotion=etudiant.promotion)
                if grilles.exists():
                    grille = grilles.first()
                    # Pour chaque UE de la grille, trouver la note correspondante
                    ues = grille.ues.all()
                    for grilleue in ues:
                        # Trouver la note correspondante pour cet étudiant et cette UE
                        try:
                            grilleetudiant = GrilleEtudiant.objects.get(
                                grille=grille,
                                etudiant=etudiant
                            )
                            # Vérifier si une note existe déjà pour cette UE
                            grillenote = GrilleNote.objects.get(
                                ligne=grilleetudiant,
                                ue=grilleue
                            )
                            # Mettre à jour l'inscription avec la note de la grille
                            # Note: on utilise la note de la grille telle quelle
                            # Le calcul dépend du modèle Inscription
                            # On va simplement copier la note
                            if grillenote.note is not None:
                                # Calculer la note pour le modèle Inscription
                                # Selon le modèle, note = note_interro + note_tp + note_examen
                                # Mais ici on prend simplement la note de la grille
                                inscription.note = grillenote.note
                                inscription.save(update_fields=['note'])
                                compte += 1
                        except (GrilleEtudiant.DoesNotExist, GrilleNote.DoesNotExist):
                            # Aucune correspondance, on passe à la suivante
                            continue
            messages.success(request,
                f'{compte} note(s) synchronisée(s) depuis la grille vers inscription.')

    return render(request, 'app/reglages.html', {
        'conflits': HistoriquePromotion.etapes_conflictuelles(),
        'nb_supprimes': nb_supprimes,
        'nb_total_etapes': HistoriquePromotion.objects.count(),
        'nb_matricules_a_regenerer': Etudiant.objects.exclude(
            numero_etudiant__istartswith='ET').count(),
        'nb_matricules_regeneres': nb_matricules_regeneres,
    })


class UserRoleManageView(RoleRequiredMixin, View):
    """Interface (hors admin Django) de gestion des rôles des utilisateurs.

    Réservée au rôle ``admin`` : elle permet de consulter la liste des
    utilisateurs et de changer le rôle de chacun.

    Sécurité :
    - le contrôle d'accès est fait côté serveur par ``RoleRequiredMixin``
      (le rôle est relu dans ``UserProfile.role`` à chaque requête) ;
    - le changement de rôle se fait exclusivement en POST avec jeton CSRF ;
    - le rôle demandé est validé contre ``UserRole.CHOICES`` (jamais de valeur
      arbitraire injectée en base) ;
    - l'administrateur ne peut pas retirer son propre rôle d'administrateur
      (sinon plus personne ne pourrait plus administrer les rôles).
    """

    allowed_roles = [UserRole.ADMIN]
    template_name = 'app/user_role_manage.html'

    def handle_no_permission(self):
        """Refus explicite avec message (au lieu d'une 403 brute)."""
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        messages.error(
            self.request,
            "Accès refusé : la gestion des rôles est réservée aux administrateurs.")
        return redirect('dashboard')

    def _contexte(self):
        # On passe par les profils explicitement : la relation inversée
        # ``user.profile`` peut être absente (utilisateur créé avant la
        # migration) ou périmée en cache.
        profils = {
            p.user_id: p
            for p in UserProfile.objects.select_related('user')
            .filter(user__isnull=False)
        }
        utilisateurs = []
        for u in User.objects.order_by('username'):
            profil = profils.get(u.pk)
            if profil is None:
                profil = UserProfile.ensure_for(u)
            utilisateurs.append({
                'pk': u.pk,
                'username': u.username,
                'nom': u.get_full_name(),
                'email': u.email,
                'is_active': u.is_active,
                'role': profil.role,
                'role_label': profil.get_role_display(),
            })
        return {
            'users': utilisateurs,
            'roles': UserRole.CHOICES,
            'role_labels': dict(UserRole.CHOICES),
        }

    def get(self, request):
        return render(request, self.template_name, self._contexte())

    def post(self, request):
        action = (request.POST.get('action') or 'changer_role').strip()

        # -------------------- SUPPRESSION D'UN UTILISATEUR --------------------
        if action == 'supprimer':
            username = (request.POST.get('username') or '').strip()
            if not username:
                messages.error(
                    request, "Aucun utilisateur sélectionné pour la suppression.")
                return redirect('user_role_manage')

            try:
                target = User.objects.get(username=username)
            except User.DoesNotExist:
                messages.error(
                    request, "Utilisateur « %s » introuvable." % username)
                return redirect('user_role_manage')

            # Garde-fou : l'administrateur ne peut pas se supprimer lui-même.
            if target == request.user:
                messages.error(
                    request, "Vous ne pouvez pas supprimer votre propre compte.")
                return redirect('user_role_manage')

            # Suppression en cascade : le UserProfile (OneToOne CASCADE) est
            # supprimé automatiquement avec l'utilisateur.
            target.delete()

            messages.success(
                request,
                "L'utilisateur « %s » a été supprimé." % username)
            return redirect('user_role_manage')

        # -------------------- CHANGEMENT DE RÔLE --------------------
        username = (request.POST.get('username') or '').strip()
        role = (request.POST.get('role') or '').strip()

        if not username or not role:
            messages.error(
                request, "Veuillez sélectionner un utilisateur et un rôle.")
            return render(request, self.template_name, self._contexte())

        if role not in dict(UserRole.CHOICES):
            messages.error(request, "Rôle inconnu : %s." % role)
            return render(request, self.template_name, self._contexte())

        try:
            target = User.objects.get(username=username)
        except User.DoesNotExist:
            messages.error(
                request, "Utilisateur « %s » introuvable." % username)
            return render(request, self.template_name, self._contexte())

        # Garde-fou : on ne permet pas à l'admin de se retirer son propre rôle.
        if target == request.user and role != UserRole.ADMIN:
            messages.error(
                request,
                "Vous ne pouvez pas retirer votre propre rôle d'administrateur.")
            return render(request, self.template_name, self._contexte())

        profil = UserProfile.ensure_for(target)
        ancien_role = profil.role
        if ancien_role == role:
            messages.info(
                request,
                "Le rôle de %s est déjà « %s »."
                % (target.username, dict(UserRole.CHOICES)[role]))
            return redirect('user_role_manage')

        profil.role = role
        profil.save()

        messages.success(
            request,
            "Rôle de %s : « %s » → « %s »."
            % (target.username,
               dict(UserRole.CHOICES)[ancien_role],
               dict(UserRole.CHOICES)[role]))
        return redirect('user_role_manage')


class ProfilView(LoginRequiredMixin, SuccessMessageMixin, View):
    """Page personnelle de l'utilisateur connecte.

    Permet de consulter et modifier ses propres informations (nom, prenom,
    email) et de visualiser son role. Le changement de role reste reserve
    aux administrateurs depuis la page « Gestion des roles ».
    """

    template_name = 'app/profil.html'
    form_class = ProfilForm
    success_message = "Votre profil a été mis à jour."

    def get(self, request):
        form = self.form_class(instance=request.user)
        return render(request, self.template_name, {
            'form': form,
            'profil': getattr(request.user, 'profile', None),
        })

    def post(self, request):
        form = self.form_class(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            if hasattr(request.user, '_role_cache'):
                del request.user._role_cache
            messages.success(request, self.success_message)
            return redirect('profil')
        return render(request, self.template_name, {
            'form': form,
            'profil': getattr(request.user, 'profile', None),
        })
