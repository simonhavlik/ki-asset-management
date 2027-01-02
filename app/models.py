from datetime import datetime, date, timedelta
from typing import Dict
from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import UserMixin
from .extensions import db

# Association table for many-to-many between analyses and analysts (including opponents)
analysis_analysts = db.Table(
    'analysis_analysts',
    db.Column('analysis_id', db.Integer, db.ForeignKey('analyses.id', ondelete='CASCADE'), primary_key=True),
    db.Column('user_id', db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
    db.Column('role', db.String(20), default='analyst', primary_key=True),  # 'analyst' or 'opponent'
    db.UniqueConstraint('analysis_id', 'user_id', 'role', name='unique_analysis_user_role')
)

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=True)  # null for inactive accounts
    full_name = db.Column(db.String(255))
    is_admin = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime, nullable=True)
    email_verified = db.Column(db.Boolean, default=False)
    # Hot-stock purchase alerts. Admins toggle it per member; members can unsubscribe from the email.
    hot_stock_emails = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())

    # Relationships
    analyses = db.relationship('Analysis', secondary=analysis_analysts,
                               backref=db.backref('analysts', lazy='dynamic'))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        return str(self.id)

    def __repr__(self):
        return f'<User {self.email}>'

class Company(db.Model):
    __tablename__ = 'companies'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    ticker_symbol = db.Column(db.String(50), nullable=True)
    sector = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Relationships
    analyses = db.relationship('Analysis', backref='company', lazy='dynamic')
    stock_prices = db.relationship('StockPrice', backref='company', lazy='dynamic')

    def __repr__(self):
        return f'<Company {self.name} ({self.ticker_symbol})>'


class CompanyTickerMapping(db.Model):
    __tablename__ = 'company_ticker_maps'
    id = db.Column(db.Integer, primary_key=True)
    company_name = db.Column(db.String(255), unique=True, nullable=False)
    ticker_symbol = db.Column(db.String(50), nullable=True)
    source = db.Column(db.String(50))  # 'manual', 'deepseek', 'yfinance'
    is_other_event = db.Column(db.Boolean, default=False)
    last_updated = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<CompanyTickerMapping {self.company_name} -> {self.ticker_symbol}>'

class Analysis(db.Model):
    __tablename__ = 'analyses'
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False)
    analysis_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(50), nullable=False)  # 'On Watchlist', 'Refused', etc.
    comment = db.Column(db.Text)
    files_media = db.Column(db.Text)  # comma-separated file paths
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    csv_upload_id = db.Column(db.Integer, db.ForeignKey('csv_uploads.id'), nullable=True)
    purchase_date = db.Column(db.Date, nullable=True)
    is_in_portfolio = db.Column(db.Boolean, default=False)

    # Generated column for approval (SQLite does not support generated columns directly,
    # we'll compute it as a property)
    @property
    def is_approved(self):
        return self.status == 'On Watchlist'

    @property
    def analysts_list(self):
        """Return users with role 'analyst' for this analysis."""
        from .models import User
        return User.query.join(analysis_analysts).filter(
            analysis_analysts.c.analysis_id == self.id,
            analysis_analysts.c.role == 'analyst'
        ).all()

    @property
    def opponents_list(self):
        """Return users with role 'opponent' for this analysis."""
        from .models import User
        return User.query.join(analysis_analysts).filter(
            analysis_analysts.c.analysis_id == self.id,
            analysis_analysts.c.role == 'opponent'
        ).all()

    def __repr__(self):
        return f'<Analysis {self.company_id} {self.analysis_date}>'

class StockPrice(db.Model):
    __tablename__ = 'stock_prices'
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    close_price = db.Column(db.Numeric(10, 2), nullable=False)
    volume = db.Column(db.BigInteger, nullable=True)
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow)

    db.UniqueConstraint('company_id', 'date', name='unique_company_date')

    def __repr__(self):
        return f'<StockPrice {self.company_id} {self.date} {self.close_price}>'

class PerformanceCalculation(db.Model):
    __tablename__ = 'performance_calculations'
    id = db.Column(db.Integer, primary_key=True)
    analysis_id = db.Column(db.Integer, db.ForeignKey('analyses.id'), nullable=False)
    calculation_date = db.Column(db.Date, nullable=False)
    price_at_analysis = db.Column(db.Numeric(10, 2), nullable=False)
    price_current = db.Column(db.Numeric(10, 2), nullable=False)
    return_pct = db.Column(db.Numeric(10, 2), nullable=False)
    calculated_at = db.Column(db.DateTime, default=datetime.utcnow)

    db.UniqueConstraint('analysis_id', 'calculation_date', name='unique_analysis_calculation')

    # Relationship
    analysis = db.relationship('Analysis', backref='performance_calculations')

    def __repr__(self):
        return f'<PerformanceCalculation {self.analysis_id} {self.calculation_date}>'

class ActivityLog(db.Model):
    __tablename__ = 'activity_logs'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    action = db.Column(db.String(255), nullable=False)
    details = db.Column(db.Text)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    ip_address = db.Column(db.String(45), nullable=True)

    user = db.relationship('User', backref='activity_logs')

    def __repr__(self):
        return f'<ActivityLog {self.user_id} {self.action}>'

class CsvUpload(db.Model):
    __tablename__ = 'csv_uploads'
    id = db.Column(db.Integer, primary_key=True)
    filename = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    processed_at = db.Column(db.DateTime, nullable=True)
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    row_count = db.Column(db.Integer, default=0)

    uploader = db.relationship('User', backref='csv_uploads')
    analyses = db.relationship('Analysis', backref='csv_upload', lazy='dynamic')

    def __repr__(self):
        return f'<CsvUpload {self.filename}>'

class PasswordResetToken(db.Model):
    __tablename__ = 'password_reset_tokens'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    token_hash = db.Column(db.String(255), nullable=False, index=True)
    token_type = db.Column(db.String(20), nullable=False)  # 'registration' or 'reset'
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, default=False)

    user = db.relationship('User', backref='tokens')

    def __repr__(self):
        return f'<PasswordResetToken {self.user_id} {self.token_type}>'


class AnalystMapping(db.Model):
    __tablename__ = 'analyst_mappings'
    id = db.Column(db.Integer, primary_key=True)
    analyst_name = db.Column(db.String(255), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='analyst_mappings')

    def __repr__(self):
        return f'<AnalystMapping {self.analyst_name} -> {self.user_id}>'


class Vote(db.Model):
    __tablename__ = 'votes'
    id = db.Column(db.Integer, primary_key=True)
    analysis_id = db.Column(db.Integer, db.ForeignKey('analyses.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    vote = db.Column(db.Boolean, nullable=False)  # True = yes/add, False = no/remove
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    analysis = db.relationship('Analysis', backref='votes')
    user = db.relationship('User', backref='votes')

    __table_args__ = (
        db.UniqueConstraint('analysis_id', 'user_id', name='unique_vote_per_analysis_user'),
        db.Index('idx_vote_analysis_vote', 'analysis_id', 'vote'),  # Optimized for vote counting queries
    )

    def __repr__(self):
        return f'<Vote {self.analysis_id} {self.user_id} {self.vote}>'


class PortfolioPurchase(db.Model):
    __tablename__ = 'portfolio_purchases'
    id = db.Column(db.Integer, primary_key=True)
    analysis_id = db.Column(db.Integer, db.ForeignKey('analyses.id'), nullable=False)
    purchase_date = db.Column(db.Date, nullable=False)
    added_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    added_at = db.Column(db.DateTime, default=datetime.utcnow)

    analysis = db.relationship('Analysis', backref='portfolio_purchases')
    user = db.relationship('User', backref='portfolio_purchases')

    costs = db.relationship('PortfolioPurchaseCosts', uselist=False, cascade='all, delete-orphan')

    __table_args__ = (db.UniqueConstraint('analysis_id', name='unique_purchase_per_analysis'),)

    def __repr__(self):
        return f'<PortfolioPurchase {self.analysis_id} {self.purchase_date}>'


class PortfolioPurchaseCosts(db.Model):
    """Recorded acquisition amounts, independent of market price snapshots."""

    __tablename__ = 'portfolio_purchase_costs'
    purchase_id = db.Column(db.Integer, db.ForeignKey('portfolio_purchases.id'), primary_key=True)
    unit_price = db.Column(db.Numeric(18, 6))
    price_currency = db.Column(db.String(3))
    ancillary_costs = db.Column(db.Numeric(18, 6))
    costs_currency = db.Column(db.String(3))


class BenchmarkPrice(db.Model):
    """Cached benchmark/index prices (SPY, VT, EEMS, etc.) for performance comparison."""
    __tablename__ = 'benchmark_prices'
    id = db.Column(db.Integer, primary_key=True)
    ticker = db.Column(db.String(20), nullable=False, index=True)  # 'SPY', 'VT', 'EEMS'
    date = db.Column(db.Date, nullable=False)
    close_price = db.Column(db.Numeric(10, 2), nullable=False)
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    db.UniqueConstraint('ticker', 'date', name='unique_ticker_date')
    
    def __repr__(self):
        return f'<BenchmarkPrice {self.ticker} {self.date} {self.close_price}>'


class Idea(db.Model):
    """Stock ideas shared on the public wall."""
    __tablename__ = 'ideas'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    content = db.Column(db.Text, nullable=False)
    sentiment = db.Column(db.String(20), default='neutral')  # bullish, bearish, neutral
    ticker = db.Column(db.String(20), nullable=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Anonymous thumbs-up clicks from before per-member voting. Kept as a
    # baseline so old ideas keep their standing; new votes live in IdeaVote.
    likes_count = db.Column(db.Integer, default=0)

    # Relationships
    author = db.relationship('User', backref='ideas')
    comments = db.relationship('IdeaComment', backref='idea', lazy='dynamic', cascade='all, delete-orphan')
    votes = db.relationship('IdeaVote', backref='idea', lazy='dynamic', cascade='all, delete-orphan')
    attachments = db.relationship('IdeaAttachment', backref='idea', lazy='dynamic', cascade='all, delete-orphan',
                                  order_by='IdeaAttachment.created_at')
    
    @property
    def author_name(self):
        return self.author.full_name or self.author.email.split('@')[0] if self.author else 'Unknown'
    
    @property
    def likes(self):
        return self.likes_count
    
    def __repr__(self):
        return f'<Idea {self.title}>'


class IdeaComment(db.Model):
    """Comments on stock ideas."""
    __tablename__ = 'idea_comments'
    id = db.Column(db.Integer, primary_key=True)
    idea_id = db.Column(db.Integer, db.ForeignKey('ideas.id'), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationships
    author = db.relationship('User', backref='idea_comments')
    
    @property
    def author_name(self):
        return self.author.full_name or self.author.email.split('@')[0] if self.author else 'Unknown'
    
    def __repr__(self):
        return f'<IdeaComment {self.id}>'


class IdeaVote(db.Model):
    """One member's up (+1) or down (-1) vote on a wall idea."""
    __tablename__ = 'idea_votes'
    id = db.Column(db.Integer, primary_key=True)
    idea_id = db.Column(db.Integer, db.ForeignKey('ideas.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    value = db.Column(db.SmallInteger, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('idea_id', 'user_id', name='uq_idea_vote_user'),)


class IdeaAttachment(db.Model):
    """Metadata only. The file itself lives in private Cloudflare R2."""
    __tablename__ = 'idea_attachments'
    id = db.Column(db.Integer, primary_key=True)
    idea_id = db.Column(db.Integer, db.ForeignKey('ideas.id'), nullable=False, index=True)
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    object_key = db.Column(db.String(255), nullable=False, unique=True)
    content_type = db.Column(db.String(150), nullable=False)
    size_bytes = db.Column(db.Integer, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    uploader = db.relationship('User')
    __table_args__ = (db.UniqueConstraint('idea_id', 'sha256', name='uq_idea_attachment_digest'),)

    @property
    def is_html(self):
        return self.content_type.startswith('text/html')

    @property
    def is_image(self):
        return self.content_type.startswith('image/')

class CompanySectorCache(db.Model):
    """Cached sector information for companies to avoid repeated API calls."""
    __tablename__ = 'company_sector_cache'
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=False, unique=True)
    sector = db.Column(db.String(100), nullable=True)
    industry = db.Column(db.String(100), nullable=True)
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationship
    company = db.relationship('Company', backref=db.backref('sector_cache', uselist=False))
    
    def __repr__(self):
        return f'<CompanySectorCache {self.company_id}: {self.sector}>'


class OverviewDataCache(db.Model):
    """
    Database-backed cache for overview page data.
    Persists across deployments on Render.
    """
    __tablename__ = 'overview_data_cache'
    
    id = db.Column(db.Integer, primary_key=True)
    filter_type = db.Column(db.String(50), nullable=False, unique=True, index=True)
    
    # JSON data
    portfolio_performance = db.Column(db.JSON, default=dict)
    series_all = db.Column(db.JSON, default=list)
    series_1y = db.Column(db.JSON, default=list)
    sector_stats = db.Column(db.JSON, default=list)
    analyst_rankings = db.Column(db.JSON, default=list)
    positive_ratio = db.Column(db.Float, default=0)
    total_positions = db.Column(db.Integer, default=0)
    
    # Metadata
    cached_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=True)
    
    def is_fresh(self, expiry_days=7):
        """Check if cache is still valid."""
        if self.expires_at:
            return datetime.utcnow() < self.expires_at
        # Default 7 days from cached_at
        return datetime.utcnow() < self.cached_at + timedelta(days=expiry_days)
    
    def to_dict(self):
        """Convert to dictionary for template use."""
        return {
            'portfolio_performance': self.portfolio_performance,
            'series_all': self.series_all,
            'series_1y': self.series_1y,
            'sector_stats': self.sector_stats,
            'analyst_rankings': self.analyst_rankings,
            'positive_ratio': self.positive_ratio,
            'total_positions': self.total_positions,
            'cached_at': self.cached_at.isoformat() if self.cached_at else None,
        }
    
    def __repr__(self):
        return f'<OverviewDataCache {self.filter_type}: {self.cached_at}>'


class BlogPost(db.Model):
    """Blog posts for KI Asset Management website."""
    __tablename__ = 'blog_posts'
    
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    slug = db.Column(db.String(255), unique=True, nullable=False, index=True)
    
    # SEO fields
    meta_description = db.Column(db.String(300), nullable=True)
    meta_keywords = db.Column(db.String(255), nullable=True)
    og_image = db.Column(db.String(500), nullable=True)  # Open Graph image URL
    
    # Content
    excerpt = db.Column(db.Text, nullable=True)  # Short summary for previews
    content = db.Column(db.Text, nullable=False)  # Main content (HTML/Markdown)
    content_type = db.Column(db.String(20), default='html')  # 'html' or 'markdown'
    pdf_path = db.Column(db.String(500), nullable=True)  # Path to PDF file for PDF blog posts
    pdf_binary = db.deferred(db.Column(db.LargeBinary, nullable=True))
    # Listing pages need only existence, never the whole document payload.
    has_pdf_binary = db.column_property(db.func.length(pdf_binary) > 0)
    pdf_content_type = db.Column(db.String(100), nullable=True)  # MIME type of stored PDF
    pdf_filename_db = db.Column(db.String(255), nullable=True)  # Original filename for download
    additional_pdfs = db.Column(db.JSON, nullable=True)  # List of additional PDFs [{name, path, type, desc}]
    
    # Author & Publishing
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    published_at = db.Column(db.DateTime, nullable=True)  # Null = draft
    
    # Visibility & Status
    is_public = db.Column(db.Boolean, default=False)  # Publicly visible
    is_featured = db.Column(db.Boolean, default=False)  # Featured on homepage
    status = db.Column(db.String(20), default='draft')  # 'draft', 'published', 'archived'
    
    # Engagement
    view_count = db.Column(db.Integer, default=0)
    
    # Category/Tags
    category = db.Column(db.String(50), nullable=True)
    tags = db.Column(db.String(255), nullable=True)  # Comma-separated tags
    doc_type = db.Column(db.String(20), default='research')  # 'research' or 'presentation'
    
    # Relationships
    author = db.relationship('User', backref='blog_posts')
    attachments = db.relationship('BlogPostAttachment', backref='post', lazy='dynamic', cascade='all, delete-orphan')
    
    @property
    def author_name(self):
        """Get author display name."""
        if self.author:
            return self.author.full_name or self.author.email.split('@')[0]
        return 'Unknown'
    
    @property
    def is_published(self):
        """Check if post is published and public."""
        return self.status == 'published' and self.is_public and self.published_at
    
    @property
    def primary_file_ext(self):
        """Lower-case extension of the primary attached file ('' if unknown)."""
        base = (self.pdf_filename or self.pdf_path or '').lower().split('?')[0].rsplit('/', 1)[-1]
        return base.rsplit('.', 1)[-1] if '.' in base else ''

    @property
    def has_stored_pdf(self):
        # Respect uploads/removals not flushed yet without forcing a blob load.
        if 'pdf_binary' in self.__dict__:
            return bool(self.__dict__['pdf_binary'])
        return bool(self.has_pdf_binary)

    @property
    def is_pdf_post(self):
        """True only when the primary file is an inline-viewable PDF.

        Presentations (.pptx/.ppt) are downloadable, not iframe-renderable, so
        they must not take the inline-PDF code path.
        """
        ext = self.primary_file_ext
        if ext and ext != 'pdf':
            return False
        # Database PDF always works
        if self.has_stored_pdf:
            return True
        # Filesystem PDF - check if file exists
        if self.pdf_path:
            import os
            from flask import current_app
            try:
                full_path = os.path.join(current_app.root_path, 'static', self.pdf_path)
                return os.path.exists(full_path)
            except Exception:
                return False
        return False
    
    @property
    def pdf_filename(self):
        """Get the PDF filename from the path or db storage."""
        if self.pdf_filename_db:
            return self.pdf_filename_db
        if not self.pdf_path:
            return None
        return self.pdf_path.split('/')[-1]
    
    @property
    def pdf_url(self):
        """Get the URL to serve the PDF (from database or filesystem)."""
        # Priority 1: Database storage (preferred for Render/Neon)
        if self.has_stored_pdf:
            return f"/blog/pdf/{self.id}"
        
        # Priority 2: Filesystem (legacy) - only if file actually exists
        if self.pdf_path:
            import os
            from flask import current_app
            try:
                full_path = os.path.join(current_app.root_path, 'static', self.pdf_path)
                if os.path.exists(full_path):
                    from flask import url_for
                    return url_for('static', filename=self.pdf_path)
            except Exception:
                pass
        
        return None
    
    @property
    def additional_files_list(self):
        """Get additional PDFs as a list."""
        if not self.additional_pdfs:
            return []
        if isinstance(self.additional_pdfs, list):
            return self.additional_pdfs
        return []
    
    @property
    def reading_time(self):
        """Estimate reading time in minutes."""
        if not self.content:
            return 1
        # Average reading speed: 200 words per minute
        word_count = len(self.content.split())
        return max(1, round(word_count / 200))
    
    @property
    def tag_list(self):
        """Get tags as a list."""
        if not self.tags:
            return []
        return [tag.strip() for tag in self.tags.split(',') if tag.strip()]
    
    @property
    def formatted_date(self):
        """Get formatted publish date."""
        if self.published_at:
            return self.published_at.strftime('%B %d, %Y')
        return self.created_at.strftime('%B %d, %Y')
    
    def get_excerpt(self, max_length=200):
        """Get excerpt or generate from content."""
        if self.excerpt:
            return self.excerpt
        # Strip HTML tags and truncate
        import re
        text = re.sub(r'<[^>]+>', '', self.content)
        if len(text) > max_length:
            return text[:max_length].rsplit(' ', 1)[0] + '...'
        return text
    
    def generate_slug(self):
        """Generate URL-friendly slug from title."""
        import re
        slug = re.sub(r'[^\w\s-]', '', self.title).strip().lower()
        slug = re.sub(r'[-\s]+', '-', slug)
        # Add timestamp for uniqueness
        from datetime import datetime
        timestamp = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        return f"{slug}-{timestamp}"
    
    def __repr__(self):
        return f'<BlogPost {self.title}>'


class BlogPostAttachment(db.Model):
    """Additional files attached to blog posts (PDFs, models, etc.)."""
    __tablename__ = 'blog_post_attachments'
    
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey('blog_posts.id'), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    file_type = db.Column(db.String(50), nullable=False)  # 'research_pdf', 'presentation_pdf', 'model', 'supplemental'
    file_size = db.Column(db.Integer, nullable=True)  # in bytes
    description = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    @property
    def file_url(self):
        """Get the URL for the file."""
        from flask import url_for
        return url_for('static', filename=self.file_path)
    
    def __repr__(self):
        return f'<BlogPostAttachment {self.file_name} ({self.file_type})>'


class SystemSettings(db.Model):
    """System settings for automated recalculation and other configuration."""
    __tablename__ = 'system_settings'
    
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text, nullable=True)
    value_type = db.Column(db.String(20), default='string')  # string, integer, boolean, json
    description = db.Column(db.String(255))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    @staticmethod
    def get(key: str, default=None):
        """Get a setting value by key."""
        setting = SystemSettings.query.filter_by(key=key).first()
        if not setting:
            return default
        
        if setting.value_type == 'boolean':
            return setting.value in ('true', 'True', '1', 'yes')
        elif setting.value_type == 'integer':
            try:
                return int(setting.value)
            except (ValueError, TypeError):
                return default
        elif setting.value_type == 'json':
            import json
            try:
                return json.loads(setting.value)
            except (json.JSONDecodeError, TypeError):
                return default
        return setting.value
    
    @staticmethod
    def set(key: str, value, value_type: str = 'string', description: str = None):
        """Set a setting value."""
        setting = SystemSettings.query.filter_by(key=key).first()
        if not setting:
            setting = SystemSettings(key=key, value_type=value_type, description=description)
            db.session.add(setting)
        
        if value_type == 'boolean':
            setting.value = 'true' if value else 'false'
        elif value_type == 'json':
            import json
            setting.value = json.dumps(value)
        else:
            setting.value = str(value)
        
        db.session.commit()
        return setting
    
    def __repr__(self):
        return f'<SystemSettings {self.key}: {self.value}>'


class RecalculationLog(db.Model):
    """Logs for automated recalculation runs."""
    __tablename__ = 'recalculation_logs'
    
    id = db.Column(db.Integer, primary_key=True)
    run_type = db.Column(db.String(50), nullable=False)  # 'manual', 'scheduled', 'automated'
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default='running')  # 'running', 'completed', 'failed'
    duration_seconds = db.Column(db.Float, nullable=True)
    
    # Statistics
    analyses_processed = db.Column(db.Integer, default=0)
    prices_updated = db.Column(db.Integer, default=0)
    calculations_updated = db.Column(db.Integer, default=0)
    errors_count = db.Column(db.Integer, default=0)
    
    # Details
    error_message = db.Column(db.Text, nullable=True)
    details = db.Column(db.JSON, nullable=True)
    
    def mark_completed(self, stats: Dict = None):
        """Mark the log as completed with statistics."""
        from datetime import timedelta
        self.completed_at = datetime.utcnow()
        self.duration_seconds = (self.completed_at - self.started_at).total_seconds()
        self.status = 'completed'
        
        if stats:
            self.analyses_processed = stats.get('analyses_processed', 0)
            self.prices_updated = stats.get('prices_updated', 0)
            self.calculations_updated = stats.get('calculations_updated', 0)
            self.errors_count = stats.get('errors_count', 0)
        
        db.session.commit()
    
    def mark_failed(self, error_message: str):
        """Mark the log as failed with error message."""
        from datetime import timedelta
        self.completed_at = datetime.utcnow()
        self.duration_seconds = (self.completed_at - self.started_at).total_seconds()
        self.status = 'failed'
        self.error_message = error_message
        db.session.commit()
    
    def __repr__(self):
        return f'<RecalculationLog {self.run_type}: {self.status} at {self.started_at}>'


class EmailOutbox(db.Model):
    """Emails no provider could deliver, retried from inside the app.

    Two independent things break outbound mail in production: Render blocks SMTP
    outright ([Errno 101]) and an API provider can run out of credit or quota. A
    failed send used to be logged and dropped, so password-reset links simply
    never arrived. Failed sends now land here and are retried by the scheduler
    (or on demand with ``flask send-outbox``) instead of being lost.
    """
    __tablename__ = 'email_outbox'

    id = db.Column(db.Integer, primary_key=True)
    recipient = db.Column(db.String(255), nullable=False)
    subject = db.Column(db.String(255), nullable=False)
    text_body = db.Column(db.Text)
    html_body = db.Column(db.Text)
    # pending -> sent | failed (after MAX_ATTEMPTS)
    status = db.Column(db.String(16), default='pending', nullable=False, index=True)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    last_error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    sent_at = db.Column(db.DateTime, nullable=True)

    MAX_ATTEMPTS = 5

    def __repr__(self):
        return f'<EmailOutbox {self.id} to={self.recipient} {self.status} attempts={self.attempts}>'


class AnalystDashboardCache(db.Model):
    """Database-backed copy of one analyst's dashboard payload.

    The dashboard only existed in the process cache (SimpleCache), which is wiped
    by every deploy *and* every Render idle spin-down - so the first login after
    either paid the full ~19s recomputation (pandas series, every analyst's
    performance, AI insights). The overview page never had this problem because
    it is stored in the database; this gives the dashboard the same property.

    Rows are keyed by the 'dash' cache generation, so a data refresh invalidates
    them without deleting anything: a stale row simply does not match and is
    recomputed (and overwritten) on the next visit.
    """
    __tablename__ = 'analyst_dashboard_cache'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                        unique=True, nullable=False, index=True)
    generation = db.Column(db.String(64), nullable=False)
    payload = db.Column(db.Text, nullable=False)
    cached_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<AnalystDashboardCache user={self.user_id} gen={self.generation}>'


class CalculationSnapshot(db.Model):
    """Last successful scheduled calculation, shared across workers/restarts."""
    __tablename__ = 'calculation_snapshots'

    key = db.Column(db.String(255), primary_key=True)
    payload = db.Column(db.Text, nullable=False)
    cached_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class MaintenanceRun(db.Model):
    """Durable import history, shared by manual and scheduled runs."""
    __tablename__ = 'maintenance_runs'
    id = db.Column(db.Integer, primary_key=True)
    job = db.Column(db.String(40), nullable=False, index=True)
    run_type = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='running')
    started_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    completed_at = db.Column(db.DateTime)
    details = db.Column(db.JSON)
    error = db.Column(db.Text)


class PurchaseRecommendation(db.Model):
    """An analyst's time-limited stock vote, supporting both legacy For/Against and Buy/Watchlist/Not interested."""
    __tablename__ = 'purchase_recommendations'
    id = db.Column(db.Integer, primary_key=True)
    # Both are empty for an opportunity on a company the club has not analysed yet.
    analysis_id = db.Column(db.Integer, db.ForeignKey('analyses.id'), nullable=True, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=True, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    # 'analysis' = an eligible analysis; 'opportunity' = any company, outside the eligibility rule.
    kind = db.Column(db.String(20), nullable=False, default='analysis', server_default='analysis')
    # 'decision' = new Buy / Watchlist / Not interested voting; 'legacy' = old For / Against proposals.
    voting_format = db.Column(db.String(20), nullable=False, default='decision', server_default='legacy')
    share_token = db.Column(db.String(64), nullable=True, unique=True, index=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    meeting_date = db.Column(db.Date, nullable=True)
    opportunity_name = db.Column(db.String(255))
    opportunity_ticker = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    window_started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    withdrawn_at = db.Column(db.DateTime)
    rationale = db.Column(db.Text, nullable=False, default='')
    eligibility_mode = db.Column(db.String(20), nullable=False)
    board_yes = db.Column(db.Integer, nullable=False, default=0)
    board_no = db.Column(db.Integer, nullable=False, default=0)
    # Last "hot stock" email to all members; the next one is allowed an hour later.
    hot_sent_at = db.Column(db.DateTime)
    analysis = db.relationship('Analysis')
    company = db.relationship('Company')
    author = db.relationship('User')

    @property
    def is_legacy(self):
        return (self.voting_format or 'legacy') == 'legacy'

    @property
    def is_opportunity(self):
        return self.kind == 'opportunity'

    @property
    def company_name(self):
        company = self.analysis.company if self.analysis else self.company
        return company.name if company else (self.opportunity_name or '—')

    @property
    def ticker(self):
        company = self.analysis.company if self.analysis else self.company
        return (company.ticker_symbol if company else self.opportunity_ticker) or '—'


class PurchaseRecommendationVote(db.Model):
    __tablename__ = 'purchase_recommendation_votes'
    id = db.Column(db.Integer, primary_key=True)
    recommendation_id = db.Column(db.Integer, db.ForeignKey('purchase_recommendations.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    # Legacy binary column (True=yes/buy, False=no/not_interested, None=watchlist/neutral)
    vote = db.Column(db.Boolean, nullable=True)
    # Decision format choice: 'buy', 'watchlist', 'not_interested', 'neutral' (None for legacy rows)
    choice = db.Column(db.String(20), nullable=True)
    # Where the vote came from: 'web', 'share_link', 'extension', 'screenshot', 'manual'
    source = db.Column(db.String(30), nullable=False, default='web', server_default='web')
    round_no = db.Column(db.Integer, nullable=True)
    raw_identity = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user = db.relationship('User')
    __table_args__ = (
        db.UniqueConstraint('recommendation_id', 'user_id', name='uq_purchase_recommendation_vote'),
        db.Index('ix_purchase_recommendation_vote_count', 'recommendation_id', 'vote'),
        db.Index('ix_purchase_recommendation_vote_choice', 'recommendation_id', 'choice'),
    )

    @property
    def effective_choice(self):
        if self.choice:
            return self.choice
        if self.vote is True:
            return 'buy'
        if self.vote is False:
            return 'not_interested'
        return 'neutral'


class NotionMember(db.Model):
    """Read-only mirror of the Notion KI AM members database."""
    __tablename__ = 'notion_members'
    id = db.Column(db.Integer, primary_key=True)
    notion_page_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    member_code = db.Column(db.String(40), nullable=True)
    full_name = db.Column(db.String(255), nullable=False, default='')
    notion_person_name = db.Column(db.String(255), nullable=True)
    email = db.Column(db.String(255), nullable=True, index=True)
    roles = db.Column(db.JSON, nullable=False, default=list)
    responsibilities = db.Column(db.JSON, nullable=False, default=list)
    is_active_member = db.Column(db.Boolean, nullable=False, default=True)
    is_retired = db.Column(db.Boolean, nullable=False, default=False)
    notes = db.Column(db.Text, nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    synced_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user = db.relationship('User', backref='notion_memberships')


class MemberAlias(db.Model):
    """Persistent verified mapping from an email or Google Meet display name to a canonical KI member."""
    __tablename__ = 'member_aliases'
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(30), nullable=False)  # 'email', 'meet_name', 'display_name', 'notion_name'
    normalized_value = db.Column(db.String(255), nullable=False)
    raw_value = db.Column(db.String(255), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    verified = db.Column(db.Boolean, nullable=False, default=False)
    confidence = db.Column(db.Float, nullable=False, default=1.0)
    source = db.Column(db.String(30), nullable=False, default='manual')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    user = db.relationship('User', backref='member_aliases')
    __table_args__ = (
        db.UniqueConstraint('kind', 'normalized_value', name='uq_member_alias_kind_value'),
    )


class VotingUnassignedVote(db.Model):
    """Votes captured from Meet/screenshots/share-links whose identity is not yet linked to a User."""
    __tablename__ = 'voting_unassigned_votes'
    id = db.Column(db.Integer, primary_key=True)
    recommendation_id = db.Column(db.Integer, db.ForeignKey('purchase_recommendations.id', ondelete='CASCADE'),
                                  nullable=False, index=True)
    raw_name = db.Column(db.String(255), nullable=False, default='')
    raw_email = db.Column(db.String(255), nullable=True)
    choice = db.Column(db.String(20), nullable=False)  # 'buy', 'watchlist', 'not_interested', 'neutral'
    source = db.Column(db.String(30), nullable=False, default='extension')
    round_no = db.Column(db.Integer, nullable=True)
    # 'pending_ai', 'unassigned', 'flagged', 'resolved'
    status = db.Column(db.String(20), nullable=False, default='unassigned', index=True)
    suggested_user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    confidence = db.Column(db.Float, nullable=True)
    ai_reason = db.Column(db.String(255), nullable=True)
    resolved_user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    comment_body = db.Column(db.String(1000), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    suggested_user = db.relationship('User', foreign_keys=[suggested_user_id])
    resolved_user = db.relationship('User', foreign_keys=[resolved_user_id])


class VotingCaptureBatch(db.Model):
    """Async processing tracker for screenshot imports and Meet extension captures."""
    __tablename__ = 'voting_capture_batches'
    id = db.Column(db.Integer, primary_key=True)
    recommendation_id = db.Column(db.Integer, db.ForeignKey('purchase_recommendations.id', ondelete='CASCADE'),
                                  nullable=False, index=True)
    source = db.Column(db.String(30), nullable=False, default='screenshot')
    status = db.Column(db.String(20), nullable=False, default='processing', index=True)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    summary = db.Column(db.JSON, nullable=False, default=dict)
    error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)


class VotingExtensionToken(db.Model):
    """Personal bearer token for the Chrome/Firefox Google Meet voting extension."""
    __tablename__ = 'voting_extension_tokens'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    token_hash = db.Column(db.String(128), unique=True, nullable=False, index=True)
    label = db.Column(db.String(100), nullable=False, default='Meet extension')
    last_used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    revoked_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User')


class PurchaseRecommendationEvent(db.Model):
    """Append-only history of window changes, withdrawal and ballot changes."""
    __tablename__ = 'purchase_recommendation_events'
    id = db.Column(db.Integer, primary_key=True)
    recommendation_id = db.Column(db.Integer, db.ForeignKey('purchase_recommendations.id'), nullable=False, index=True)
    actor_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    details = db.Column(db.JSON, nullable=False, default=dict)
    actor = db.relationship('User')


class PurchaseRecommendationComment(db.Model):
    """Short member discussion under one recommendation."""
    __tablename__ = 'purchase_recommendation_comments'
    id = db.Column(db.Integer, primary_key=True)
    recommendation_id = db.Column(db.Integer, db.ForeignKey('purchase_recommendations.id'), nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    body = db.Column(db.String(1000), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    author = db.relationship('User')


class PurchaseRecommendationAttachment(db.Model):
    """Metadata only. The binary object lives in private Cloudflare R2."""
    __tablename__ = 'purchase_recommendation_attachments'
    id = db.Column(db.Integer, primary_key=True)
    recommendation_id = db.Column(db.Integer, db.ForeignKey('purchase_recommendations.id'), nullable=False, index=True)
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    object_key = db.Column(db.String(255), nullable=False, unique=True)
    content_type = db.Column(db.String(150), nullable=False)
    size_bytes = db.Column(db.Integer, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    uploader = db.relationship('User')
    __table_args__ = (db.UniqueConstraint('recommendation_id', 'sha256', name='uq_recommendation_attachment_digest'),)


class ClubPortfolioSnapshot(db.Model):
    """The club's actual holdings and cash on one date, imported from the standard portfolio workbook.

    Every upload adds (or replaces) the snapshot for its as-of date, so past states stay readable.
    """
    __tablename__ = 'club_portfolio_snapshots'
    id = db.Column(db.Integer, primary_key=True)
    as_of = db.Column(db.Date, nullable=False, unique=True, index=True)
    cash_czk = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    fx = db.Column(db.JSON, nullable=False, default=dict)  # {"USD": 22.298, "EUR": 24.45}
    source_filename = db.Column(db.String(255))
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    uploaded_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    positions = db.relationship('ClubPortfolioPosition', backref='snapshot', cascade='all, delete-orphan',
                                order_by='ClubPortfolioPosition.ticker')

    @property
    def invested_czk(self):
        return sum(float(p.cost_czk or 0) for p in self.positions)

    @property
    def market_value_czk(self):
        return sum(float(p.market_value_czk or 0) for p in self.positions)

    @property
    def nav_czk(self):
        return self.market_value_czk + float(self.cash_czk or 0)


class ClubPortfolioPosition(db.Model):
    __tablename__ = 'club_portfolio_positions'
    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, db.ForeignKey('club_portfolio_snapshots.id', ondelete='CASCADE'),
                            nullable=False, index=True)
    ticker = db.Column(db.String(30), nullable=False)
    name = db.Column(db.String(255))
    sector = db.Column(db.String(100))
    country = db.Column(db.String(10))
    currency = db.Column(db.String(3), nullable=False)
    shares = db.Column(db.Numeric(18, 6), nullable=False)
    avg_price = db.Column(db.Numeric(18, 6))      # average purchase price, local currency
    market_price = db.Column(db.Numeric(18, 6))   # local currency
    fx_rate = db.Column(db.Numeric(18, 6))        # local -> CZK
    cost_czk = db.Column(db.Numeric(18, 2))
    market_value_czk = db.Column(db.Numeric(18, 2))
    company_id = db.Column(db.Integer, db.ForeignKey('companies.id'), nullable=True)
    __table_args__ = (db.UniqueConstraint('snapshot_id', 'ticker', name='uq_club_position_ticker'),)

    @property
    def return_pct(self):
        if not self.avg_price or self.market_price is None:
            return None
        return (float(self.market_price) / float(self.avg_price) - 1) * 100
