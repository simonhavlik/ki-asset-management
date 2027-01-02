from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired
from wtforms import BooleanField, IntegerField, StringField, TextAreaField, SelectField
from wtforms.validators import InputRequired, NumberRange, Length, Optional


class RecommendationForm(FlaskForm):
    analysis_id = IntegerField(validators=[InputRequired()])
    days = IntegerField(validators=[InputRequired(), NumberRange(min=7, max=30)])
    rationale = TextAreaField(validators=[Optional(), Length(max=2000)])
    file = FileField(validators=[Optional()])


class OpportunityForm(FlaskForm):
    """Any company: not analysed yet, not voted on yet, or another analyst's analysis."""
    company_name = StringField(validators=[InputRequired(), Length(min=1, max=120)])
    ticker = StringField(validators=[Optional(), Length(max=20)])
    days = IntegerField(validators=[InputRequired(), NumberRange(min=7, max=30)])
    rationale = TextAreaField(validators=[Optional(), Length(max=2000)])
    file = FileField(validators=[Optional()])


class SuggestForm(FlaskForm):
    """One composer for every proposal: company name or ticker."""
    stock = StringField(validators=[InputRequired(), Length(min=1, max=120)])
    days = IntegerField(validators=[InputRequired(), NumberRange(min=7, max=30)])
    rationale = TextAreaField(validators=[Optional(), Length(max=2000)])
    file = FileField(validators=[Optional()])
    hot = BooleanField()


class StartVoteForm(FlaskForm):
    """Admin quick-start form for today's scheduled analysis or any past stock."""
    analysis_id = IntegerField(validators=[Optional()])
    stock = StringField(validators=[Optional(), Length(max=120)])
    days = IntegerField(default=14, validators=[Optional(), NumberRange(min=1, max=30)])
    rationale = TextAreaField(validators=[Optional(), Length(max=2000)])
    hot = BooleanField()


class EditRecommendationForm(FlaskForm):
    rationale = TextAreaField(validators=[Optional(), Length(max=2000)])


class CommentForm(FlaskForm):
    body = StringField(validators=[InputRequired(), Length(max=1000)])


class ExtendForm(FlaskForm):
    days = IntegerField(validators=[InputRequired(), NumberRange(min=7, max=30)])


class BallotForm(FlaskForm):
    vote = SelectField(
        choices=[
            ('buy', 'Buy'),
            ('watchlist', 'Watchlist'),
            ('not_interested', 'Not interested'),
            ('yes', 'Yes'),
            ('no', 'No'),
            ('remove', 'Remove'),
        ],
        validators=[InputRequired()],
    )


class EligibilityForm(FlaskForm):
    mode = SelectField(choices=[('board', 'Board approval'), ('approved', 'Approved analyses'),
                                ('any', 'No restriction')], validators=[InputRequired()])


class WithdrawForm(FlaskForm):
    pass


class AttachmentForm(FlaskForm):
    file = FileField(validators=[FileRequired()])
